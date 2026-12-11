import sqlite3
import tempfile
import unittest
from pathlib import Path

from bridge.dedupe import EventStore


class EventStoreTest(unittest.TestCase):
    def test_first_seen_true_then_false(self):
        store = EventStore(":memory:")
        self.assertTrue(store.mark_once("ev_1"))
        self.assertFalse(store.mark_once("ev_1"))
        self.assertTrue(store.mark_once("ev_2"))
        store.close()

    def test_empty_event_id_never_blocks(self):
        store = EventStore(":memory:")
        self.assertTrue(store.mark_once(""))
        self.assertTrue(store.mark_once(""))
        store.close()

    def test_expired_events_are_forgotten(self):
        now = [1000.0]
        store = EventStore(":memory:", ttl_seconds=10, clock=lambda: now[0])
        self.assertTrue(store.mark_once("ev_1"))
        now[0] += 11
        self.assertTrue(store.mark_once("ev_1"))
        store.close()

    def test_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "nested" / "events.db")
            first = EventStore(path)
            self.assertTrue(first.mark_once("ev_1"))
            first.close()

            second = EventStore(path)
            self.assertFalse(second.mark_once("ev_1"))
            second.close()

    def test_schema_is_created(self):
        store = EventStore(":memory:")
        store.mark_once("ev_1")
        rows = store._conn.execute("SELECT COUNT(*) FROM seen_events").fetchone()
        self.assertEqual(rows[0], 1)
        store.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            store.mark_once("ev_2")


if __name__ == "__main__":
    unittest.main()
