"""Minimal Feishu (Lark) open-platform client.

Only the two calls the bridge needs:

* ``tenant_access_token/internal`` — app credentials to a short-lived token
* ``im/v1/messages`` — post to a chat / reply to a message as the bot

The token is kept in memory only; it is never written to disk, logged, or
returned to callers.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

RATE_LIMIT_CODES = frozenset({99991400, 99991401})
PERMISSION_CODES = frozenset({99991663, 99991672})


class FeishuError(RuntimeError):
    """Feishu API returned a non-zero code or was unreachable."""

    def __init__(self, message: str, code: int | None = None, permission_related: bool = False):
        super().__init__(message)
        self.code = code
        self.permission_related = permission_related


@dataclass(frozen=True)
class SendResult:
    message_id: str


def _as_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


class FeishuClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        api_base: str = "https://open.feishu.cn",
        timeout: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._sleep = sleep
        self._max_retries = max_retries
        self._clock = clock
        self._token = ""
        self._token_expires_at = 0.0
        self._lock = threading.Lock()

    # -- transport -----------------------------------------------------
    def _request(self, method: str, path: str, body: dict[str, Any] | None, token: str | None) -> dict[str, Any]:
        url = f"{self._api_base}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", "application/json; charset=utf-8")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b"{}"
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {}
            code = payload.get("code") if isinstance(payload.get("code"), int) else exc.code
            raise FeishuError(
                f"feishu http {exc.code}: {_as_text(payload, 'msg') or 'no message'}",
                code=code,
                permission_related=exc.code in (401, 403) or code in PERMISSION_CODES,
            ) from exc
        except urllib.error.URLError as exc:
            raise FeishuError(f"feishu unreachable: {exc.reason}") from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise FeishuError("feishu returned a non-JSON body") from exc
        if not isinstance(payload, dict):
            raise FeishuError("feishu returned an unexpected body")
        return payload

    # -- auth ----------------------------------------------------------
    def tenant_token(self) -> str:
        with self._lock:
            now = self._clock()
            if self._token and now < self._token_expires_at:
                return self._token
            payload = self._request(
                "POST",
                "/open-apis/auth/v3/tenant_access_token/internal",
                {"app_id": self._app_id, "app_secret": self._app_secret},
                None,
            )
            if payload.get("code") != 0:
                raise FeishuError(
                    "cannot obtain tenant_access_token: "
                    f"{_as_text(payload, 'msg') or 'unknown error'} (check app_id/app_secret)",
                    code=payload.get("code") if isinstance(payload.get("code"), int) else None,
                    permission_related=True,
                )
            token = _as_text(payload, "tenant_access_token")
            if not token:
                raise FeishuError("tenant_access_token missing from feishu response")
            expire = payload.get("expire")
            ttl = expire if isinstance(expire, int) and expire > 0 else 7200
            self._token = token
            self._token_expires_at = now + max(60, ttl - 60)
            return token

    # -- messaging -----------------------------------------------------
    def _send(self, path: str, body: dict[str, Any]) -> SendResult:
        last_error: FeishuError | None = None
        for attempt in range(self._max_retries + 1):
            token = self.tenant_token()
            payload = self._request("POST", path, body, token)
            code = payload.get("code")
            if code == 0:
                data = payload.get("data") or {}
                message_id = data.get("message_id") if isinstance(data, dict) else None
                if not message_id:
                    raise FeishuError("feishu accepted the message but returned no message_id")
                return SendResult(message_id=str(message_id))
            last_error = FeishuError(
                f"feishu send failed: {_as_text(payload, 'msg') or 'unknown error'}",
                code=code if isinstance(code, int) else None,
                permission_related=code in PERMISSION_CODES,
            )
            if code in RATE_LIMIT_CODES and attempt < self._max_retries:
                self._sleep(min(2 ** attempt, 8))
                continue
            raise last_error
        raise last_error or FeishuError("feishu send failed")

    def send_to_chat(self, chat_id: str, text: str) -> SendResult:
        query = urllib.parse.urlencode({"receive_id_type": "chat_id"})
        return self._send(
            f"/open-apis/im/v1/messages?{query}",
            {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
        )

    def reply_to_message(self, message_id: str, text: str) -> SendResult:
        quoted = urllib.parse.quote(message_id, safe="")
        return self._send(
            f"/open-apis/im/v1/messages/{quoted}/reply",
            {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
        )
