"""Optional built-in fallback: announce a finished issue into Feishu.

The default integration is **push mode**: ``FeishuNotifier`` (or any agent
that owns the task) reads ``GET /internal/pending-results``, reads the issue
itself for the real conclusion, and then calls ``POST /internal/reply``. The
bridge only tracks the reply state machine (``pending -> claimed -> relayed``).

Setting ``FEISHU_RESULT_POLL_ENABLED=true`` adds a slow safety net for a
deployment that has no notifier yet. It deliberately does **not** read issue
comments: relaying conclusions is the notifier's job, and this fallback only
announces the identifier, the terminal status and the URL. It shares the same
atomic claim as ``/internal/reply``, so a poller and a push consumer can never
post at the same time:

* a poller claims a row before doing any work; a concurrent notifier claim
  fails with ``409 result_claimed``;
* a row that is not terminal yet is released back to ``pending``;
* an announced status is remembered per status (``status_relayed_*``) and is
  never posted twice; ``result_relayed`` is **never** set here, so a later
  ``/internal/reply`` can still deliver the final conclusion after the issue
  moves from ``in_review`` to ``done``.

Every poll costs one status call per issue; keep the interval >= 60s.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from .core import InboundProcessor
from .store import BridgeStore

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({"done", "cancelled", "in_review"})

_IN_REVIEW_TEXT = "已移交评审"
_ENDED_TEXT = "已结束"


class IssueStatusPoller:
    def __init__(
        self,
        store: BridgeStore,
        multica: Any,
        processor: InboundProcessor,
        *,
        terminal_statuses: Iterable[str] = TERMINAL_STATUSES,
        claim_timeout: float = 600.0,
    ) -> None:
        self._store = store
        self._multica = multica
        self._processor = processor
        self._terminal = frozenset(terminal_statuses)
        self._claim_timeout = claim_timeout

    def tick(self, limit: int = 20) -> int:
        """Check pending results once; returns the number of results relayed."""
        relayed = 0
        for record in self._store.pending_results(limit=limit, claim_timeout=self._claim_timeout):
            if not self._store.claim_result(
                record.message_id, owner="poller", claim_timeout=self._claim_timeout
            ):
                continue  # a push consumer already owns it
            try:
                issue = self._multica.get_issue(record.issue_id)
                status = getattr(issue, "status", "")
                if status not in self._terminal:
                    self._store.release_result(record.message_id)
                    continue
                if getattr(record, "status_relayed_status", "") == status:
                    # This exact status was already announced; announce again
                    # only when the issue moves to a different terminal state.
                    # Still stamp ``status_relayed_at``: releasing the claim
                    # alone leaves ``updated_at`` untouched, so the row would
                    # stay in the LIMIT window forever and starve newer rows.
                    self._store.mark_status_relayed(record.message_id, status)
                    continue
                identifier = (
                    getattr(issue, "identifier", "")
                    or record.issue_identifier
                    or record.issue_id
                )
                url = getattr(issue, "url", "")
                delivered = self._processor.relay_result(
                    message_id=record.message_id,
                    text=self._compose(identifier, status, url),
                )
                # ``False`` means durably queued in the outbox, which is still
                # a successful hand-off. Record the *status* only: the final
                # result stays pending for the push-mode notifier.
                self._store.mark_status_relayed(record.message_id, status)
                relayed += 1
                logger.info(
                    "relayed terminal status %s for message %s (delivered=%s)",
                    status,
                    record.message_id,
                    delivered,
                )
            except Exception as exc:
                self._store.release_result(record.message_id)
                logger.warning("cannot relay issue %s: %s", record.issue_id, exc)
        return relayed

    @staticmethod
    def _compose(identifier: str, status: str, url: str) -> str:
        heading = (
            f"{identifier} "
            f"{_IN_REVIEW_TEXT if status == 'in_review' else _ENDED_TEXT}"
            f"（状态：{status}）"
        )
        parts = [heading]
        if url:
            parts.append(url)
        return "\n".join(parts)
