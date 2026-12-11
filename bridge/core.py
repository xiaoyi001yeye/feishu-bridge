"""Inbound pipeline: Feishu message -> Multica issue.

This module is transport independent on purpose. The WebSocket long
connection and the legacy HTTP callback both hand it an envelope shaped like
Feishu's ``im.message.receive_v1`` payload, and every rule lives here so it
is unit-testable without sockets:

* reject bot/self messages, non-whitelisted chats and senders;
* require an actual @bot mention, decided by the bot ``open_id``;
* parse ``text`` and rich-text ``post`` bodies, dropping @ placeholders;
* claim ``message_id`` in SQLite *before* scheduling, so Feishu redelivery
  across a reconnect or a process restart can never create a second issue;
* acknowledge in the transport thread, then create the issue in the worker
  pool, then reply with the identifier;
* reply with the failure reason for every error -- never fail silently.

Delivery is **at-least-once**: a claim that never reached an issue is replayed
on the next start regardless of age, so an acknowledgement is never followed
by silence. The window between a successful ``multica issue create`` and
binding its id to the row can create one duplicate issue if the process is
killed inside it; ``messages.message_id`` remains the operator's dedupe key.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .config import Config
from .replier import DirectReplier, ReplyPort
from .router import resolve_agent
from .store import STATUS_FAILED, STATUS_PROCESSING, BridgeStore, MessageRecord
from .text import build_description, extract_text, message_link, title_from

logger = logging.getLogger(__name__)

IM_RECEIVE_V1 = "im.message.receive_v1"
ACK_TEXT = "已受理，正在创建任务…"
SUPPORTED_MESSAGE_TYPES = frozenset({"text", "post"})

# Gate reasons. ``accepted`` and ``duplicate`` are normal; the rest are
# deliberate drops, not errors (permission/CLI/parse errors are replied to).
REASON_ACCEPTED = "accepted"
REASON_DUPLICATE = "duplicate"
REASON_NO_MESSAGE = "no message"
REASON_BOT_MESSAGE = "bot message ignored"
REASON_INCOMPLETE = "incomplete message"
REASON_CHAT_NOT_ALLOWED = "chat not allowed"
REASON_SENDER_NOT_ALLOWED = "sender not allowed"
REASON_NOT_GROUP = "not a group message"
REASON_NOT_ADDRESSED = "not addressed to bot"
REASON_UNSUPPORTED_TYPE = "unsupported message type"
REASON_EMPTY_TEXT = "empty text"
REASON_IGNORED_TYPE = "ignored event type"
REASON_BAD_ENVELOPE = "unsupported event envelope"
REASON_SHUTTING_DOWN = "bridge is shutting down"


@dataclass(frozen=True)
class GateResult:
    accepted: bool
    reason: str

    @property
    def duplicate(self) -> bool:
        return self.reason == REASON_DUPLICATE


def normalize_envelope(payload: Mapping[str, Any]) -> tuple[str | None, str, dict[str, Any]]:
    """Return ``(event_type, event_id, event)`` for v2 and legacy envelopes."""
    header = payload.get("header")
    if isinstance(header, Mapping):
        event_type = header.get("event_type")
        event_id = header.get("event_id")
        event = payload.get("event")
        return (
            event_type if isinstance(event_type, str) else None,
            event_id if isinstance(event_id, str) else "",
            dict(event) if isinstance(event, Mapping) else {},
        )
    event = payload.get("event")
    if isinstance(event, Mapping):
        event_type = event.get("type")
        return (
            event_type if isinstance(event_type, str) else None,
            payload.get("uuid") if isinstance(payload.get("uuid"), str) else "",
            dict(event),
        )
    return None, "", {}


def _open_id(sender: Mapping[str, Any]) -> str:
    sender_id = sender.get("sender_id")
    if isinstance(sender_id, Mapping) and isinstance(sender_id.get("open_id"), str):
        return sender_id["open_id"]
    return ""


def mentions_bot(mentions: list[Any], bot_open_id: str) -> bool:
    """True when at least one mention is the bot itself.

    When the bot ``open_id`` is configured (it is always required at startup)
    the decision is made **only** by ``mention.id.open_id``: a mention that
    merely carries ``mentioned_type == "bot"`` may be a different bot in the
    group and must not create a task. ``mentioned_type`` is a fallback for
    envelopes that carry no bot open_id at all.
    """
    for mention in mentions:
        if not isinstance(mention, Mapping):
            continue
        mention_id = mention.get("id")
        open_id = mention_id.get("open_id") if isinstance(mention_id, Mapping) else None
        if bot_open_id:
            if open_id == bot_open_id:
                return True
            continue
        if mention.get("mentioned_type") == "bot":
            return True
    return False


class InboundProcessor:
    def __init__(
        self,
        config: Config,
        multica: Any,
        store: BridgeStore,
        *,
        replier: ReplyPort | None = None,
        feishu: Any | None = None,
        submit: Callable[..., Any] | None = None,
        chat_share_link: str = "",
        max_workers: int = 4,
    ) -> None:
        self._config = config
        self._multica = multica
        self._store = store
        self._replier = replier or DirectReplier(feishu)
        self._share_link = chat_share_link
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="feishu-bridge")
        self._submit = submit or self._executor.submit
        self._closed = False
        # One in-process lock guards both the sqlite claim and the in-flight
        # set, so "claim then begin" is atomic: a redelivery arriving while a
        # slow CLI is running must never reclaim the row and create a second
        # issue. It is also the ordering point for shutdown.
        self._state_lock = threading.Lock()
        self._inflight: set[str] = set()
        self._accepting = True

    # -- lifecycle -------------------------------------------------------
    def begin_shutdown(self) -> None:
        """Stop accepting new messages before the worker pool is closed.

        Called from the signal handler. Frames already inside the SDK receive
        loop are rejected with ``shutting down`` instead of racing a closing
        executor.
        """
        with self._state_lock:
            self._accepting = False

    @property
    def accepting(self) -> bool:
        with self._state_lock:
            return self._accepting

    # -- transport entry points -----------------------------------------
    def accept_envelope(self, payload: Mapping[str, Any]) -> GateResult:
        """Entry point for an already-authenticated event (WebSocket)."""
        event_type, event_id, event = normalize_envelope(payload)
        if event_type is None:
            return GateResult(False, REASON_BAD_ENVELOPE)
        if event_type != IM_RECEIVE_V1:
            return GateResult(False, REASON_IGNORED_TYPE)
        return self.accept_message(event, event_id=event_id)

    def accept_message(self, event: Mapping[str, Any], *, event_id: str = "") -> GateResult:
        if not self.accepting:
            return GateResult(False, REASON_SHUTTING_DOWN)

        message = event.get("message")
        if not isinstance(message, Mapping):
            return GateResult(False, REASON_NO_MESSAGE)

        sender = event.get("sender")
        sender = sender if isinstance(sender, Mapping) else {}
        sender_open_id = _open_id(sender)
        if sender.get("sender_type") == "app" or (
            sender_open_id and sender_open_id == self._config.feishu_bot_open_id
        ):
            return GateResult(False, REASON_BOT_MESSAGE)

        chat_id = message.get("chat_id")
        message_id = message.get("message_id")
        if not isinstance(chat_id, str) or not chat_id or not isinstance(message_id, str) or not message_id:
            return GateResult(False, REASON_INCOMPLETE)

        if chat_id not in self._config.allowed_chat_ids:
            logger.info("ignored message from non-whitelisted chat %s", chat_id)
            return GateResult(False, REASON_CHAT_NOT_ALLOWED)

        chat_type = message.get("chat_type")
        if isinstance(chat_type, str) and chat_type and chat_type != "group":
            return GateResult(False, REASON_NOT_GROUP)

        allowed_senders = self._config.allowed_sender_open_ids
        if allowed_senders and sender_open_id not in allowed_senders:
            logger.info("ignored message from non-whitelisted sender %s", sender_open_id)
            return GateResult(False, REASON_SENDER_NOT_ALLOWED)

        mentions = message.get("mentions")
        mentions = mentions if isinstance(mentions, list) else []
        if self._config.require_bot_mention and not mentions_bot(mentions, self._config.feishu_bot_open_id):
            logger.info("ignored message %s: it does not @ the bot", message_id)
            return GateResult(False, REASON_NOT_ADDRESSED)

        message_type = message.get("message_type")
        if message_type not in SUPPORTED_MESSAGE_TYPES:
            self._reply(message_id, "目前只支持文本或富文本消息：请直接 @我 并输入一句话需求。")
            return GateResult(False, REASON_UNSUPPORTED_TYPE)

        text = extract_text(message, mentions, self._config.feishu_bot_open_id)
        if not text:
            self._reply(message_id, "没读到文字内容，请 @我 后直接描述需求。")
            return GateResult(False, REASON_EMPTY_TEXT)

        agent = resolve_agent(text, self._config.route_rules, self._config.default_agent)

        if not self._claim_and_begin(
            message_id,
            event_id=event_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            text=text,
            agent=agent,
        ):
            if self.in_flight(message_id):
                logger.info("message %s is still in flight here; ignoring redelivery", message_id)
            else:
                logger.info("duplicate message ignored: %s", message_id)
            return GateResult(False, REASON_DUPLICATE)

        # Acknowledge here, on the transport thread, *before* handing the slow
        # CLI work to the pool. A saturated pool must never delay the receipt.
        self._store.set_status(message_id, STATUS_PROCESSING)
        self._reply(message_id, ACK_TEXT)
        try:
            self._submit(
                self.process_message,
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                sender_open_id=sender_open_id,
                sender_name="",
                agent=agent,
                ack=False,
            )
        except RuntimeError:
            # The executor is already closed: this is a shutdown race, not a
            # task failure. Leave the row replayable and tell the user.
            logger.exception("cannot schedule message processing for %s", message_id)
            self._finish(message_id)
            self._reply(message_id, "服务正在重启，这条消息已保留，重启后继续创建任务。")
            return GateResult(False, REASON_SHUTTING_DOWN)
        return GateResult(True, REASON_ACCEPTED)

    # -- claim / in-flight bookkeeping -----------------------------------
    def _claim_and_begin(self, message_id: str, **claim_kwargs: Any) -> bool:
        """Claim the message and mark it in flight under one lock."""
        with self._state_lock:
            already_in_flight = message_id in self._inflight
            claimed = self._store.claim_message(
                message_id,
                stale_after=self._config.message_stale_seconds,
                reclaim_stale=not already_in_flight,
                **claim_kwargs,
            )
            if not claimed:
                return False
            self._inflight.add(message_id)
            return True

    def in_flight(self, message_id: str) -> bool:
        with self._state_lock:
            return message_id in self._inflight

    def _begin(self, message_id: str) -> bool:
        with self._state_lock:
            if message_id in self._inflight:
                return False
            self._inflight.add(message_id)
            return True

    def _finish(self, message_id: str) -> None:
        with self._state_lock:
            self._inflight.discard(message_id)

    # -- asynchronous work ----------------------------------------------
    def process_message(
        self,
        *,
        chat_id: str,
        message_id: str,
        text: str,
        sender_open_id: str,
        sender_name: str,
        agent: str,
        ack: bool = True,
    ) -> None:
        """Worker body. The entire body is guarded so no exception escapes.

        ``ack`` is ``False`` for the transport path (already acknowledged) and
        for startup replay (the user saw the receipt before the crash).
        """
        try:
            if ack:
                self._reply(message_id, ACK_TEXT)
            self._process_once(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                sender_open_id=sender_open_id,
                sender_name=sender_name,
                agent=agent,
            )
        except Exception as exc:
            logger.exception("unexpected error while processing message %s", message_id)
            record = self._store.get_message(message_id)
            if record is not None and record.issue_id:
                # An issue exists: replaying would duplicate it.
                self._store.set_status(message_id, record.status or "created")
            # Nothing was created: the row stays replayable on next boot.
            self._reply(message_id, f"处理任务时出错：{str(exc)[:200]}")
        finally:
            self._finish(message_id)

    def _process_once(
        self,
        *,
        chat_id: str,
        message_id: str,
        text: str,
        sender_open_id: str,
        sender_name: str,
        agent: str,
    ) -> None:
        self._store.set_status(message_id, STATUS_PROCESSING)

        title = title_from(text)
        description = build_description(
            text=text,
            chat_id=chat_id,
            message_id=message_id,
            sender_name=sender_name,
            sender_open_id=sender_open_id,
            chat_share_link=self._share_link,
            message_link=message_link(self._config.message_link_template, message_id),
        )
        try:
            issue = self._multica.create_issue(title=title, description=description, assignee=agent)
        except Exception as exc:
            logger.error("issue creation failed for message %s: %s", message_id, exc)
            self._store.set_status(message_id, STATUS_FAILED)
            self._reply(message_id, f"创建任务失败：{str(exc)[:200]}")
            return

        identifier = getattr(issue, "identifier", "") or "新任务"
        self._store.bind_issue(message_id, getattr(issue, "id", ""), identifier)
        logger.info("created issue %s for message %s", identifier, message_id)
        self._reply(message_id, self._created_text(issue, title, agent))

    def _created_text(self, issue: Any, title: str, agent: str) -> str:
        identifier = getattr(issue, "identifier", "") or "新任务"
        url = getattr(issue, "url", "") or ""
        lines = [f"已创建 {identifier}：{title}", f"指派给：{agent}"]
        if url:
            lines.append(url)
        lines.append("任务完成后结果会回到本群。")
        return "\n".join(lines)

    def _reply(self, message_id: str, text: str) -> None:
        try:
            self._replier.reply(message_id, text)
        except Exception as exc:  # a failed reply must never abort the task
            logger.warning("cannot reply to %s: %s", message_id, exc)

    # -- restart self-healing -------------------------------------------
    def resume_unfinished(self) -> int:
        """Replay every claim that never reached an issue.

        Unconditional by design: the bridge acknowledges before creating, so a
        crash seconds later must still produce the issue on the next start.
        A row with an ``issue_id`` is never replayed, which is what keeps the
        common path single-issue.
        """
        recovered = 0
        for record in self._store.unfinished_messages():
            if not record.text or not record.chat_id:
                logger.warning("cannot replay message %s: original text missing", record.message_id)
                self._store.set_status(record.message_id, STATUS_FAILED)
                continue
            if not self._begin(record.message_id):
                # Something is already working on it in this process.
                logger.info("skip replay of message %s: already in flight", record.message_id)
                continue
            try:
                self._submit(
                    self.process_message,
                    chat_id=record.chat_id,
                    message_id=record.message_id,
                    text=record.text,
                    sender_open_id=record.sender_open_id,
                    sender_name="",
                    agent=record.agent or self._config.default_agent,
                    ack=False,
                )
            except RuntimeError:
                self._finish(record.message_id)
                logger.warning("cannot replay message %s: bridge is shutting down", record.message_id)
                break
            recovered += 1
            logger.info("replaying unfinished message %s", record.message_id)
        return recovered

    # -- result relay ----------------------------------------------------
    def relay_result(
        self,
        *,
        message_id: str = "",
        issue_id: str = "",
        text: str = "",
        raise_on_error: bool = False,
    ) -> bool:
        """Reply a result into the original Feishu thread.

        ``message_id`` may be omitted when ``issue_id`` is known: the sqlite
        message <-> issue map resolves it. ``raise_on_error`` is used by the
        HTTP adapter so a failed *enqueue* can be reported as 5xx instead of a
        misleading 200 ``delivered:false``.
        """
        body = (text or "").strip()
        if not body:
            return False
        if not message_id and issue_id:
            record = self._store.message_for_issue(issue_id)
            message_id = record.message_id if record else ""
        if not message_id:
            logger.warning("cannot relay result: no Feishu message for issue %s", issue_id or "?")
            return False
        try:
            delivered = self._replier.reply(message_id, body)
        except Exception as exc:
            logger.error("result relay to %s failed: %s", message_id, exc)
            if raise_on_error:
                raise
            return False
        return delivered

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=True)

    @property
    def store(self) -> BridgeStore:
        return self._store

    def pending(self) -> list[MessageRecord]:
        return self._store.unfinished_messages()
