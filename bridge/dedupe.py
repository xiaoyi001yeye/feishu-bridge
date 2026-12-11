"""Deprecated: event-id-only idempotency view.

Kept so the legacy HTTP callback tests and any external import keep working;
all state now lives in :class:`bridge.store.BridgeStore`, which adds the
``message_id`` idempotency and the message <-> issue map.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Callable

from .store import BridgeStore


class EventStore(BridgeStore):
    def __init__(
        self,
        path: str,
        ttl_seconds: int = 86400,
        clock: Callable[[], float] = time.time,
        connect: Callable[..., sqlite3.Connection] = sqlite3.connect,
    ) -> None:
        super().__init__(path, ttl_seconds=ttl_seconds, clock=clock, connect=connect)
