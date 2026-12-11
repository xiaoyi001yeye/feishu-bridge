"""Reply delivery with a persistent retry outbox.

Every user-visible message the bridge posts (acknowledgement, created-issue
notice, failure notice, result relay) goes through a replier:

* ``DirectReplier``  -- one attempt, raises on failure (used in tests and in
  transports where failure is surfaced to the caller).
* ``OutboxReplier``  -- one immediate attempt, then persistent exponential
  backoff retries from SQLite. Used in production, so a Feishu hiccup at the
  moment a message is accepted never drops the reply.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Protocol

from .store import BridgeStore

logger = logging.getLogger(__name__)


class ReplyPort(Protocol):
    def reply(self, message_id: str, text: str) -> bool: ...


def _error_text(exc: BaseException, limit: int = 200) -> str:
    return (str(exc) or exc.__class__.__name__)[:limit]


class DirectReplier:
    def __init__(self, feishu: object) -> None:
        self._feishu = feishu

    def reply(self, message_id: str, text: str) -> bool:
        self._feishu.reply_to_message(message_id, text)  # type: ignore[attr-defined]
        return True


class OutboxReplier:
    def __init__(
        self,
        feishu: object,
        store: BridgeStore,
        *,
        max_attempts: int = 5,
        base_delay: float = 2.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._feishu = feishu
        self._store = store
        self._max_attempts = max(1, max_attempts)
        self._base_delay = max(0.1, base_delay)
        self._clock = clock

    def reply(self, message_id: str, text: str) -> bool:
        try:
            sent = self._feishu.reply_to_message(message_id, text)  # type: ignore[attr-defined]
            # Log the delivery id so an operator can prove which Feishu message
            # carried a receipt without needing chat read scope.
            logger.info(
                "reply to %s delivered as %s",
                message_id,
                getattr(sent, "message_id", "") or "unknown",
            )
            return True
        except Exception as exc:  # enqueue instead of losing the reply
            next_at = self._clock() + self._base_delay
            self._store.enqueue_reply(message_id, text, next_at)
            logger.warning(
                "reply to %s failed, queued for retry: %s", message_id, _error_text(exc)
            )
            return False

    def drain(self, limit: int = 20) -> int:
        """Retry due outbox entries. Returns the number delivered."""
        delivered = 0
        for record in self._store.due_outbox(limit=limit):
            try:
                self._feishu.reply_to_message(record.message_id, record.body)  # type: ignore[attr-defined]
            except Exception as exc:
                attempts = record.attempts + 1
                if attempts >= self._max_attempts:
                    self._store.mark_outbox_failed(record.id, attempts, _error_text(exc))
                    logger.error(
                        "giving up on reply to %s after %d attempts: %s",
                        record.message_id,
                        attempts,
                        _error_text(exc),
                    )
                    continue
                delay = self._base_delay * (2 ** (attempts - 1))
                self._store.mark_outbox_retry(record.id, attempts, self._clock() + delay, _error_text(exc))
                logger.info(
                    "reply retry %d/%d for %s in %.1fs failed: %s",
                    attempts,
                    self._max_attempts,
                    record.message_id,
                    delay,
                    _error_text(exc),
                )
                continue
            self._store.mark_outbox_sent(record.id)
            delivered += 1
        return delivered
