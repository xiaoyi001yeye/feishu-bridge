"""Persistent bridge state in SQLite.

Three tables, one file, no extra infrastructure:

``seen_events``
    Legacy HTTP callback idempotency (``event_id``).

``messages``
    One row per accepted Feishu ``message_id``. It is *the* idempotency key
    for issue creation -- Feishu re-delivers messages across reconnects and
    restarts, so a duplicate must never create a second issue -- and it also
    stores the ``message_id <-> issue`` mapping used to post results back
    into the original thread. The original text and resolved agent are kept
    too, so a message claimed just before a crash can be replayed on boot.

``outbox``
    Replies that could not be delivered immediately. A background drain
    retries them with exponential backoff, so an acknowledgement or result is
    never silently lost.

The store is deliberately synchronous and lock-guarded: the bridge has a
handful of threads and SQLite commits in microseconds.

``SingleInstanceLock``
    The state file is the source of truth for idempotency, so two bridge
    processes sharing one database would race on the same claim. An exclusive
    ``flock`` on ``<db>.lock`` makes "only one instance" a fact enforced by the
    kernel, not an operational convention.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable

try:  # POSIX only; the bridge runs on Linux.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

STATUS_ACCEPTED = "accepted"
STATUS_PROCESSING = "processing"
STATUS_CREATED = "created"
STATUS_FAILED = "failed"

OUTBOX_PENDING = "pending"
OUTBOX_SENT = "sent"
OUTBOX_FAILED = "failed"

# Result-reply state machine for a bound issue:
#   pending  -> nobody has taken the reply yet
#   claimed  -> a consumer (FeishuNotifier or the built-in poller) owns it
#   relayed  -> the reply was delivered or durably queued in the outbox
RESULT_PENDING = "pending"
RESULT_CLAIMED = "claimed"
RESULT_RELAYED = "relayed"

_MESSAGE_COLUMNS = (
    "message_id, event_id, chat_id, sender_open_id, text, agent, status,"
    " issue_id, issue_identifier, updated_at, result_relayed,"
    " result_state, claimed_at, claimed_by,"
    " status_relayed_at, status_relayed_status"
)


class StoreLockError(RuntimeError):
    """Another bridge process already owns this state database."""


class SingleInstanceLock:
    """Exclusive per-state-database process lock.

    Two bridge processes on the same database would both scan for unfinished
    messages and both create issues -- the idempotency claim is database
    backed, but startup replay is unconditional, so a second instance would
    duplicate work. ``flock`` is released by the kernel when the process dies
    (including SIGKILL), so a crash never leaves a stale lock behind.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock_path = "" if db_path == ":memory:" else f"{db_path}.lock"
        self._handle: object | None = None

    @property
    def path(self) -> str:
        return self._lock_path

    def acquire(self) -> None:
        if not self._lock_path:
            return  # in-memory store is inherently process-local (tests)
        if fcntl is None:  # pragma: no cover - non-POSIX
            raise StoreLockError("single-instance locking requires POSIX flock")
        parent = os.path.dirname(os.path.abspath(self._lock_path))
        os.makedirs(parent, exist_ok=True)
        handle = open(self._lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.seek(0)
            holder = handle.read().strip() or "another process"
            handle.close()
            raise StoreLockError(
                f"state database {self._db_path} is locked by {holder}; "
                "only one bridge instance may run per state file"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[union-attr]
        finally:
            handle.close()  # type: ignore[union-attr]


@dataclass(frozen=True)
class MessageRecord:
    message_id: str
    event_id: str
    chat_id: str
    sender_open_id: str
    text: str
    agent: str
    status: str
    issue_id: str
    issue_identifier: str
    updated_at: float
    result_relayed: int = 0
    result_state: str = RESULT_PENDING
    claimed_at: float = 0.0
    claimed_by: str = ""
    status_relayed_at: float = 0.0
    status_relayed_status: str = ""


@dataclass(frozen=True)
class OutboxRecord:
    id: int
    message_id: str
    body: str
    attempts: int
    next_at: float


class BridgeStore:
    def __init__(
        self,
        path: str,
        ttl_seconds: int = 86400,
        clock: Callable[[], float] = time.time,
        connect: Callable[..., sqlite3.Connection] = sqlite3.connect,
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self._conn = connect(path, check_same_thread=False)
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    event_id TEXT PRIMARY KEY,
                    seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL DEFAULT '',
                    chat_id TEXT NOT NULL DEFAULT '',
                    sender_open_id TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    issue_id TEXT NOT NULL DEFAULT '',
                    issue_identifier TEXT NOT NULL DEFAULT '',
                    result_relayed INTEGER NOT NULL DEFAULT 0,
                    result_state TEXT NOT NULL DEFAULT 'pending',
                    claimed_at REAL NOT NULL DEFAULT 0,
                    claimed_by TEXT NOT NULL DEFAULT '',
                    status_relayed_at REAL NOT NULL DEFAULT 0,
                    status_relayed_status TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_at REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )
            self._ensure_columns()
            # Rows written before the result state machine existed are
            # backfilled from the legacy boolean: a relayed result must never
            # be offered to a consumer a second time.
            self._conn.execute(
                "UPDATE messages SET result_state = ?"
                " WHERE result_relayed = 1 AND result_state <> ?",
                (RESULT_RELAYED, RESULT_RELAYED),
            )
            # Indexes are created after the ALTERs, because an old table may
            # be missing the column an index is built on.
            self._conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_issue ON messages (issue_id);
                CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox (state, next_at);
                """
            )
            self._conn.commit()

    # Columns added after 0.2.0 first shipped. ``CREATE TABLE IF NOT EXISTS``
    # never alters an existing table, so a database written by an older build
    # would otherwise fail every query with "no such column". Adding them with
    # ALTER TABLE is safe and idempotent: existing rows get the default, and a
    # fresh database (which already has them from the CREATE above) is left
    # untouched.
    _ADDED_COLUMNS = {
        "messages": {
            "event_id": "TEXT NOT NULL DEFAULT ''",
            "chat_id": "TEXT NOT NULL DEFAULT ''",
            "sender_open_id": "TEXT NOT NULL DEFAULT ''",
            "text": "TEXT NOT NULL DEFAULT ''",
            "agent": "TEXT NOT NULL DEFAULT ''",
            "issue_id": "TEXT NOT NULL DEFAULT ''",
            "issue_identifier": "TEXT NOT NULL DEFAULT ''",
            "result_relayed": "INTEGER NOT NULL DEFAULT 0",
            "result_state": "TEXT NOT NULL DEFAULT 'pending'",
            "claimed_at": "REAL NOT NULL DEFAULT 0",
            "claimed_by": "TEXT NOT NULL DEFAULT ''",
            "status_relayed_at": "REAL NOT NULL DEFAULT 0",
            "status_relayed_status": "TEXT NOT NULL DEFAULT ''",
        },
        "outbox": {
            "state": "TEXT NOT NULL DEFAULT 'pending'",
            "last_error": "TEXT NOT NULL DEFAULT ''",
        },
    }

    def _ensure_columns(self) -> None:
        for table, columns in self._ADDED_COLUMNS.items():
            existing = {
                row[1]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for name, ddl in columns.items():
                if name in existing:
                    continue
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # -- event idempotency (legacy HTTP transport) ----------------------
    def mark_event_once(self, event_id: str) -> bool:
        """Return True the first time an event_id is seen, False afterwards."""
        if not event_id:
            return True
        now = self._clock()
        with self._lock:
            self._conn.execute("DELETE FROM seen_events WHERE seen_at < ?", (now - self._ttl,))
            try:
                self._conn.execute(
                    "INSERT INTO seen_events (event_id, seen_at) VALUES (?, ?)", (event_id, now)
                )
            except sqlite3.IntegrityError:
                self._conn.commit()
                return False
            self._conn.commit()
            return True

    # Backwards-compatible alias used by the HTTP service port.
    mark_once = mark_event_once

    # -- message claims -------------------------------------------------
    def claim_message(
        self,
        message_id: str,
        event_id: str = "",
        chat_id: str = "",
        sender_open_id: str = "",
        text: str = "",
        agent: str = "",
        stale_after: float = 300.0,
        reclaim_stale: bool = True,
    ) -> bool:
        """Atomically claim a message_id for issue creation.

        True  -> this caller owns the message and must create the issue.
        False -> a previous delivery already owns it (in flight, or the issue
                 already exists): drop the duplicate.

        If an earlier attempt died between claiming and binding an issue, the
        row is reclaimed once it is older than ``stale_after`` so a redelivery
        after a crash is not lost.

        ``reclaim_stale=False`` disables that recovery. The processor uses it
        for messages that are still in flight *in this process*: a slow CLI
        must never let a redelivery reclaim the row and create a second
        issue. Only a fresh process (no live work) may reclaim.
        """
        if not message_id:
            return False
        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT status, issue_id, updated_at FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO messages (message_id, event_id, chat_id, sender_open_id, text,"
                    " agent, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message_id,
                        event_id,
                        chat_id,
                        sender_open_id,
                        text,
                        agent,
                        STATUS_ACCEPTED,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                return True
            status, issue_id, updated_at = row
            if issue_id or status in (STATUS_CREATED, STATUS_FAILED):
                return False
            if not reclaim_stale:
                return False
            if now - float(updated_at or 0.0) < stale_after:
                return False
            self._conn.execute(
                "UPDATE messages SET status = ?, event_id = ?, text = ?, agent = ?, updated_at = ?"
                " WHERE message_id = ?",
                (STATUS_ACCEPTED, event_id, text, agent, now, message_id),
            )
            self._conn.commit()
            return True

    def set_status(self, message_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET status = ?, updated_at = ? WHERE message_id = ?",
                (status, self._clock(), message_id),
            )
            self._conn.commit()

    def bind_issue(self, message_id: str, issue_id: str, identifier: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET status = ?, issue_id = ?, issue_identifier = ?,"
                " result_state = ?, claimed_at = 0, claimed_by = '',"
                " status_relayed_at = 0, status_relayed_status = '', updated_at = ?"
                " WHERE message_id = ?",
                (STATUS_CREATED, issue_id, identifier, RESULT_PENDING, self._clock(), message_id),
            )
            self._conn.commit()

    def get_message(self, message_id: str) -> MessageRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return MessageRecord(*row) if row else None

    def message_for_issue(self, issue_id: str) -> MessageRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE issue_id = ?"
                " ORDER BY updated_at DESC LIMIT 1",
                (issue_id,),
            ).fetchone()
        return MessageRecord(*row) if row else None

    def unfinished_messages(self, limit: int = 50) -> list[MessageRecord]:
        """Rows claimed but never bound to an issue.

        Deliberately **not** filtered by age: after a SIGKILL the next boot
        may happen seconds later, and at-least-once delivery is the accepted
        contract (never silently drop an acknowledged message). A bound issue
        is never returned, so restarting cannot duplicate a completed task.
        """
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages"
                " WHERE issue_id = '' AND status IN (?, ?)"
                " ORDER BY updated_at LIMIT ?",
                (STATUS_ACCEPTED, STATUS_PROCESSING, limit),
            ).fetchall()
        return [MessageRecord(*row) for row in rows]

    # -- result reply state machine -------------------------------------
    def pending_results(
        self, limit: int = 50, claim_timeout: float = 600.0
    ) -> list[MessageRecord]:
        """Bound issues whose result reply is still owed.

        Includes claims older than ``claim_timeout`` so a consumer that died
        after claiming cannot park a result forever; re-claiming those is
        allowed by :meth:`claim_result`. Rows whose status was never announced
        sort ahead of rows already announced, so the fallback poller keeps
        making progress instead of re-reading the same announced window.
        """
        cutoff = self._clock() - claim_timeout
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages"
                " WHERE issue_id != '' AND status = ?"
                " AND (result_state = ? OR (result_state = ? AND claimed_at <= ?))"
                # Rows never announced sort first, then the oldest ones. An
                # already-announced row moves to the tail when
                # ``mark_status_relayed`` stamps ``status_relayed_at``, so a
                # backlog of announced rows can never fill the LIMIT window and
                # starve a new task (fallback poller silent standstill).
                " ORDER BY status_relayed_at ASC, updated_at ASC LIMIT ?",
                (STATUS_CREATED, RESULT_PENDING, RESULT_CLAIMED, cutoff, limit),
            ).fetchall()
        return [MessageRecord(*row) for row in rows]

    def claim_result(
        self, message_id: str, owner: str = "", claim_timeout: float = 600.0
    ) -> bool:
        """Atomically take ownership of one result reply.

        True only for the one consumer that moved a fresh ``pending`` row (or
        an expired ``claimed`` row) to ``claimed``; ``relayed`` is terminal.
        """
        now = self._clock()
        cutoff = now - claim_timeout
        with self._lock:
            row = self._conn.execute(
                "SELECT issue_id, result_state, claimed_at FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                return False
            issue_id, state, claimed_at = row
            if not issue_id or state == RESULT_RELAYED:
                return False
            if state == RESULT_CLAIMED and float(claimed_at or 0.0) > cutoff:
                return False
            updated = self._conn.execute(
                "UPDATE messages SET result_state = ?, claimed_at = ?, claimed_by = ?"
                " WHERE message_id = ? AND result_state = ? AND claimed_at = ?",
                (RESULT_CLAIMED, now, owner[:80], message_id, state, claimed_at),
            )
            self._conn.commit()
            return updated.rowcount == 1

    def release_result(self, message_id: str) -> None:
        """Return a claim to ``pending`` after delivery setup failed."""
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET result_state = ?, claimed_at = 0, claimed_by = ''"
                " WHERE message_id = ? AND result_state = ?",
                (RESULT_PENDING, message_id, RESULT_CLAIMED),
            )
            self._conn.commit()

    def mark_result_relayed(self, message_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET result_relayed = 1, result_state = ?, updated_at = ?"
                " WHERE message_id = ?",
                (RESULT_RELAYED, self._clock(), message_id),
            )
            self._conn.commit()

    def mark_status_relayed(self, message_id: str, status: str) -> None:
        """Record a fallback status announcement without closing the result.

        The built-in poller only announces "this issue reached <status>"; that
        is **not** the final conclusion. It therefore must never touch
        ``result_relayed``/``result_state = relayed`` -- doing so made a later
        ``/internal/reply`` for the real conclusion an idempotent no-op.

        The claim taken for this tick is released (back to ``pending``) so the
        push-mode notifier can still claim and relay the conclusion, and the
        announced status is remembered so the same status is not posted twice.
        """
        now = self._clock()
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET status_relayed_at = ?, status_relayed_status = ?,"
                " result_state = ?, claimed_at = 0, claimed_by = '', updated_at = ?"
                " WHERE message_id = ? AND result_state <> ?",
                (now, status, RESULT_PENDING, now, message_id, RESULT_RELAYED),
            )
            self._conn.commit()

    # -- reply outbox ---------------------------------------------------
    def enqueue_reply(self, message_id: str, body: str, next_at: float) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO outbox (message_id, body, attempts, next_at, state, created_at)"
                " VALUES (?, ?, 0, ?, ?, ?)",
                (message_id, body, next_at, OUTBOX_PENDING, self._clock()),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def due_outbox(self, limit: int = 20) -> list[OutboxRecord]:
        now = self._clock()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, message_id, body, attempts, next_at FROM outbox"
                " WHERE state = ? AND next_at <= ? ORDER BY next_at LIMIT ?",
                (OUTBOX_PENDING, now, limit),
            ).fetchall()
        return [OutboxRecord(*row) for row in rows]

    def mark_outbox_sent(self, outbox_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE outbox SET state = ? WHERE id = ?", (OUTBOX_SENT, outbox_id)
            )
            self._conn.commit()

    def mark_outbox_retry(self, outbox_id: int, attempts: int, next_at: float, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE outbox SET attempts = ?, next_at = ?, last_error = ? WHERE id = ?",
                (attempts, next_at, error[:300], outbox_id),
            )
            self._conn.commit()

    def mark_outbox_failed(self, outbox_id: int, attempts: int, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE outbox SET state = ?, attempts = ?, last_error = ? WHERE id = ?",
                (OUTBOX_FAILED, attempts, error[:300], outbox_id),
            )
            self._conn.commit()

    def outbox_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) FROM outbox GROUP BY state"
            ).fetchall()
        return {str(state): int(count) for state, count in rows}

    def close(self) -> None:
        with self._lock:
            self._conn.close()
