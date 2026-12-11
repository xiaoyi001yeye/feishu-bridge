"""HTTP adapter over the transport-independent inbound pipeline.

Only three things live here: HTTP framing, request authentication, and the
legacy Feishu event callback (``POST /feishu/event``) for private deployments
that terminate TLS themselves. All message rules are in
:mod:`bridge.core`; all persistent state is in :mod:`bridge.store`.

Endpoints:

``POST /feishu/event``            legacy callback (disabled unless transport is http/both)
``POST /internal/notify``         authenticated outbound push to a whitelisted chat
``GET  /internal/pending-results`` issues whose result reply is still owed
``POST /internal/reply``          result reply into the original message thread
``GET  /healthz``                 liveness plus long-connection state
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Callable, Mapping, Protocol

from .config import Config
from .core import (
    REASON_ACCEPTED,
    REASON_DUPLICATE,
    REASON_IGNORED_TYPE,
    REASON_SHUTTING_DOWN,
    GateResult,
    InboundProcessor,
    normalize_envelope,
)
from .crypto import CryptoError, decrypt_payload, verify_signature
from .store import RESULT_CLAIMED, RESULT_RELAYED

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024


class FeishuPort(Protocol):
    def send_to_chat(self, chat_id: str, text: str) -> Any: ...

    def reply_to_message(self, message_id: str, text: str) -> Any: ...


class HttpResult:
    __slots__ = ("status", "body")

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.body = body

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, HttpResult) and self.status == other.status and self.body == other.body
        )

    def __repr__(self) -> str:
        return f"HttpResult({self.status}, {self.body!r})"


def _header_map(headers: Mapping[str, str] | Any) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


class FeishuBridgeService:
    def __init__(
        self,
        config: Config,
        feishu: FeishuPort,
        multica: Any,
        store: Any,
        submit: Callable[..., Any] | None = None,
        chat_share_link: str = "",
        replier: Any | None = None,
        processor: InboundProcessor | None = None,
    ) -> None:
        self._config = config
        self._feishu = feishu
        self._store = store
        self._processor = processor or InboundProcessor(
            config,
            multica,
            store,
            feishu=feishu,
            replier=replier,
            submit=submit,
            chat_share_link=chat_share_link,
        )

    @property
    def processor(self) -> InboundProcessor:
        return self._processor

    @property
    def callback_enabled(self) -> bool:
        return self._config.inbound_transport in ("http", "both")

    # -- legacy Feishu callback ------------------------------------------
    def handle_event(self, raw_body: bytes, headers: Mapping[str, str]) -> HttpResult:
        if not raw_body:
            return HttpResult(400, {"code": 400, "msg": "empty body"})
        if len(raw_body) > MAX_BODY_BYTES:
            return HttpResult(413, {"code": 413, "msg": "body too large"})

        header_map = _header_map(headers)
        if self._config.feishu_encrypt_key:
            valid = verify_signature(
                header_map.get("x-lark-request-timestamp", ""),
                header_map.get("x-lark-request-nonce", ""),
                header_map.get("x-lark-signature", ""),
                self._config.feishu_encrypt_key,
                raw_body,
                max_skew_seconds=self._config.feishu_max_clock_skew_seconds,
            )
            if not valid:
                logger.warning("rejected event: invalid signature or stale timestamp")
                return HttpResult(401, {"code": 401, "msg": "invalid signature"})

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            return HttpResult(400, {"code": 400, "msg": "invalid JSON"})
        if not isinstance(payload, dict):
            return HttpResult(400, {"code": 400, "msg": "invalid JSON"})

        if "encrypt" in payload:
            encrypted = payload.get("encrypt")
            if not self._config.feishu_encrypt_key:
                logger.warning("rejected event: encrypted body but FEISHU_ENCRYPT_KEY is unset")
                return HttpResult(400, {"code": 400, "msg": "encrypted event not configured"})
            try:
                payload = decrypt_payload(str(encrypted), self._config.feishu_encrypt_key)
            except CryptoError as exc:
                logger.warning("rejected event: %s", exc)
                return HttpResult(400, {"code": 400, "msg": "cannot decrypt event"})

        if payload.get("type") == "url_verification":
            token = payload.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token, self._config.feishu_verify_token):
                logger.warning("rejected url_verification: verify token mismatch")
                return HttpResult(403, {"code": 403, "msg": "verify token mismatch"})
            return HttpResult(200, {"challenge": payload.get("challenge", "")})

        token = self._verify_token(payload)
        if not token or not hmac.compare_digest(token, self._config.feishu_verify_token):
            logger.warning("rejected event: verify token mismatch")
            return HttpResult(401, {"code": 401, "msg": "verify token mismatch"})

        event_type, event_id, _ = normalize_envelope(payload)
        if event_type is None:
            return HttpResult(400, {"code": 400, "msg": "unsupported event envelope"})

        if not self._store.mark_event_once(event_id):
            return HttpResult(200, {"code": 0, "msg": "duplicate"})

        if event_type != "im.message.receive_v1":
            return HttpResult(200, {"code": 0, "msg": "ignored event type"})

        return self._gate_result(self._processor.accept_envelope(payload))

    @staticmethod
    def _verify_token(payload: Mapping[str, Any]) -> str:
        header = payload.get("header")
        if isinstance(header, Mapping) and isinstance(header.get("token"), str):
            return header["token"]
        for candidate in (payload.get("token"), (payload.get("event") or {}).get("token") if isinstance(payload.get("event"), Mapping) else None):
            if isinstance(candidate, str):
                return candidate
        return ""

    @staticmethod
    def _gate_result(result: GateResult) -> HttpResult:
        if result.accepted:
            return HttpResult(200, {"code": 0})
        if result.reason == REASON_DUPLICATE:
            return HttpResult(200, {"code": 0, "msg": "duplicate"})
        if result.reason == REASON_SHUTTING_DOWN:
            return HttpResult(503, {"code": 503, "msg": result.reason})
        if result.reason == REASON_IGNORED_TYPE:
            return HttpResult(200, {"code": 0, "msg": result.reason})
        if result.reason == REASON_ACCEPTED:  # defensive; accepted handled above
            return HttpResult(200, {"code": 0})
        return HttpResult(200, {"code": 0, "msg": result.reason})

    # -- asynchronous work (kept for API compatibility) ------------------
    def process_message(self, **kwargs: Any) -> None:
        self._processor.process_message(**kwargs)

    # -- internal notify -------------------------------------------------
    def handle_notify(self, authorization: str, raw_body: bytes) -> HttpResult:
        if not self._authorized(authorization):
            return HttpResult(401, {"ok": False, "error": {"code": "unauthorized"}})
        if len(raw_body) > MAX_BODY_BYTES:
            return HttpResult(413, {"ok": False, "error": {"code": "body_too_large"}})
        try:
            payload = json.loads(raw_body or b"{}")
        except json.JSONDecodeError:
            return HttpResult(400, {"ok": False, "error": {"code": "invalid_json"}})
        if not isinstance(payload, Mapping):
            return HttpResult(400, {"ok": False, "error": {"code": "invalid_json"}})

        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return HttpResult(400, {"ok": False, "error": {"code": "text_required"}})
        chat_id = payload.get("chat_id")
        if chat_id is None or chat_id == "":
            chat_id = self._default_chat_id()
        if not isinstance(chat_id, str) or chat_id not in self._config.allowed_chat_ids:
            return HttpResult(403, {"ok": False, "error": {"code": "chat_not_allowed"}})

        body = text.strip()
        link = payload.get("link")
        if isinstance(link, str) and link.strip() and link.strip() not in body:
            body = f"{body}\n{link.strip()}"

        try:
            sent = self._feishu.send_to_chat(chat_id, body)
        except Exception as exc:
            logger.error("notify failed for chat %s: %s", chat_id, exc)
            code = getattr(exc, "code", None)
            return HttpResult(
                502,
                {"ok": False, "error": {"code": "feishu_send_failed", "detail": str(exc)[:200], "feishu_code": code}},
            )
        return HttpResult(200, {"ok": True, "message_id": getattr(sent, "message_id", "")})

    # -- internal reply (result relay) -----------------------------------
    def handle_pending_results(self, authorization: str) -> HttpResult:
        """List bound issues whose result reply is still owed (push mode).

        The consumer (FeishuNotifier) reads this list, decides from the issue
        itself whether the task has a conclusion, then POSTs
        ``/internal/reply``. Listing does **not** claim: the claim happens
        atomically inside ``/internal/reply`` so two consumers can race
        without both posting.
        """
        if not self._authorized(authorization):
            return HttpResult(401, {"ok": False, "error": {"code": "unauthorized"}})
        lister = getattr(self._store, "pending_results", None)
        if not callable(lister):
            return HttpResult(200, {"ok": True, "results": [], "count": 0})
        try:
            records = lister(claim_timeout=self._config.result_claim_timeout_seconds)
        except TypeError:
            records = lister()
        results = [
            {
                "message_id": record.message_id,
                "issue_id": record.issue_id,
                "identifier": record.issue_identifier,
                "state": getattr(record, "result_state", "pending"),
                "claimed_at": getattr(record, "claimed_at", 0.0),
            }
            for record in records
        ]
        return HttpResult(200, {"ok": True, "count": len(results), "results": results})

    def handle_reply(self, authorization: str, raw_body: bytes) -> HttpResult:
        if not self._authorized(authorization):
            return HttpResult(401, {"ok": False, "error": {"code": "unauthorized"}})
        if len(raw_body) > MAX_BODY_BYTES:
            return HttpResult(413, {"ok": False, "error": {"code": "body_too_large"}})
        try:
            payload = json.loads(raw_body or b"{}")
        except json.JSONDecodeError:
            return HttpResult(400, {"ok": False, "error": {"code": "invalid_json"}})
        if not isinstance(payload, Mapping):
            return HttpResult(400, {"ok": False, "error": {"code": "invalid_json"}})

        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return HttpResult(400, {"ok": False, "error": {"code": "text_required"}})
        message_id = payload.get("message_id") if isinstance(payload.get("message_id"), str) else ""
        issue_id = payload.get("issue_id") if isinstance(payload.get("issue_id"), str) else ""
        if not message_id and not issue_id:
            return HttpResult(400, {"ok": False, "error": {"code": "message_id_or_issue_id_required"}})

        target = message_id or self._lookup_message(issue_id)
        if not target:
            return HttpResult(404, {"ok": False, "error": {"code": "message_not_found"}})

        record = self._lookup_record(target)
        claimed = False
        if record is not None and record.issue_id:
            state = getattr(record, "result_state", "")
            if state == RESULT_RELAYED:
                # Idempotent for a retrying consumer: the result is already in
                # the thread, so report success without posting twice.
                return HttpResult(200, {"ok": True, "delivered": False, "state": RESULT_RELAYED})
            owner = payload.get("owner") if isinstance(payload.get("owner"), str) else ""
            claimed = self._store.claim_result(
                target, owner=owner, claim_timeout=self._config.result_claim_timeout_seconds
            )
            if not claimed:
                return HttpResult(
                    409,
                    {"ok": False, "error": {"code": "result_claimed", "state": RESULT_CLAIMED}},
                )

        try:
            delivered = self._processor.relay_result(
                message_id=target, issue_id=issue_id, text=text, raise_on_error=True
            )
        except Exception as exc:
            # The outbox itself failed (e.g. sqlite error): this is a server
            # failure, not a successful "delivered:false". Release the claim so
            # the consumer can retry.
            logger.error("cannot enqueue result reply for %s: %s", target, exc)
            if claimed:
                self._store.release_result(target)
            return HttpResult(
                503,
                {
                    "ok": False,
                    "error": {"code": "reply_enqueue_failed", "detail": str(exc)[:200]},
                },
            )

        if claimed:
            # Delivered now, or durably queued in the outbox: either way this
            # result must not be offered again.
            self._store.mark_result_relayed(target)
        return HttpResult(200, {"ok": True, "delivered": delivered, "state": RESULT_RELAYED})

    def _lookup_record(self, message_id: str) -> Any | None:
        getter = getattr(self._store, "get_message", None)
        return getter(message_id) if callable(getter) else None

    def _lookup_message(self, issue_id: str) -> str:
        store = self._store
        finder = getattr(store, "message_for_issue", None)
        if finder is None or not issue_id:
            return ""
        record = finder(issue_id)
        return record.message_id if record else ""

    def _authorized(self, authorization: str) -> bool:
        if not authorization:
            return False
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        return hmac.compare_digest(token.strip(), self._config.notify_token)

    def _default_chat_id(self) -> str:
        return sorted(self._config.allowed_chat_ids)[0] if self._config.allowed_chat_ids else ""

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        self._processor.close()

    def health(self, extra: Mapping[str, Any] | None = None) -> HttpResult:
        from . import __version__

        body: dict[str, Any] = {"ok": True, "service": "feishu-bridge", "version": __version__}
        counts = getattr(self._store, "outbox_counts", None)
        if callable(counts):
            body["outbox"] = counts()
        if extra:
            body.update(dict(extra))
        return HttpResult(200, body)
