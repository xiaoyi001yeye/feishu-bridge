import tempfile
import unittest
from pathlib import Path

from bridge.store import (
    OUTBOX_FAILED,
    OUTBOX_SENT,
    STATUS_ACCEPTED,
    STATUS_CREATED,
    STATUS_FAILED,
    BridgeStore,
)


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = BridgeStore(":memory:", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)

    def test_first_claim_wins_second_is_duplicate(self):
        self.assertTrue(self.store.claim_message("om_1", chat_id="oc_1", text="hello", agent="Mika"))
        self.assertFalse(self.store.claim_message("om_1", chat_id="oc_1", text="hello", agent="Mika"))

    def test_idempotency_key_is_message_id_not_event_id(self):
        self.assertTrue(self.store.claim_message("om_1", event_id="ev_1", text="a"))
        # Feishu may redeliver the same message under a new event id.
        self.assertFalse(self.store.claim_message("om_1", event_id="ev_2", text="a"))

    def test_distinct_messages_are_independent(self):
        self.assertTrue(self.store.claim_message("om_1", text="a"))
        self.assertTrue(self.store.claim_message("om_2", text="b"))

    def test_bound_issue_is_never_reclaimed_even_when_old(self):
        self.store.claim_message("om_1", text="a")
        self.store.bind_issue("om_1", "issue-1", "RJ-1")
        self.now[0] += 100000
        self.assertFalse(self.store.claim_message("om_1", text="a"))

    def test_failed_message_is_not_reclaimed(self):
        self.store.claim_message("om_1", text="a")
        self.store.set_status("om_1", STATUS_FAILED)
        self.now[0] += 100000
        self.assertFalse(self.store.claim_message("om_1", text="a"))

    def test_stale_in_flight_claim_is_reclaimed_after_crash(self):
        self.store.claim_message("om_1", text="a")
        self.now[0] += 301
        self.assertTrue(self.store.claim_message("om_1", text="a"))

    def test_fresh_in_flight_claim_is_not_reclaimed(self):
        self.store.claim_message("om_1", text="a")
        self.now[0] += 10
        self.assertFalse(self.store.claim_message("om_1", text="a"))

    def test_empty_message_id_is_rejected(self):
        self.assertFalse(self.store.claim_message("", text="a"))

    def test_reclaim_can_be_disabled_for_a_live_in_flight_claim(self):
        # A slow CLI must not let a redelivery reclaim a claim that this
        # process is still working on: that is how a second issue appeared.
        self.store.claim_message("om_1", text="a")
        self.now[0] += 1000
        self.assertFalse(self.store.claim_message("om_1", text="a", reclaim_stale=False))
        self.assertEqual(self.store.get_message("om_1").status, STATUS_ACCEPTED)

    def test_reclaim_reenabled_still_recovers_the_same_row(self):
        self.store.claim_message("om_1", text="a")
        self.now[0] += 1000
        self.assertFalse(self.store.claim_message("om_1", text="a", reclaim_stale=False))
        # A fresh process has no live work, so it may reclaim the stale row.
        self.assertTrue(self.store.claim_message("om_1", text="a", reclaim_stale=True))


class RestartTest(unittest.TestCase):
    def test_claim_survives_process_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "nested" / "state.db")
            first = BridgeStore(path)
            self.assertTrue(first.claim_message("om_1", text="a", agent="Mika"))
            first.bind_issue("om_1", "issue-1", "RJ-1")
            first.close()

            second = BridgeStore(path)
            self.assertFalse(second.claim_message("om_1", text="a"))
            record = second.get_message("om_1")
            self.assertIsNotNone(record)
            self.assertEqual(record.issue_id, "issue-1")
            self.assertEqual(record.issue_identifier, "RJ-1")
            second.close()

    def test_unfinished_claims_are_recovered_on_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            first = BridgeStore(path, clock=lambda: 1000.0)
            first.claim_message("om_crash", text="crashed", agent="Mika")
            first.close()

            second = BridgeStore(path, clock=lambda: 2000.0)
            recovered = second.unfinished_messages()
            self.assertEqual([row.message_id for row in recovered], ["om_crash"])
            self.assertEqual(recovered[0].text, "crashed")
            self.assertEqual(recovered[0].agent, "Mika")
            second.close()

    def test_bound_issues_are_not_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            first = BridgeStore(path, clock=lambda: 1000.0)
            first.claim_message("om_ok", text="done", agent="Mika")
            first.bind_issue("om_ok", "issue-1", "RJ-1")
            first.close()

            second = BridgeStore(path, clock=lambda: 2000.0)
            self.assertEqual(second.unfinished_messages(), [])
            second.close()

    def test_old_database_upgrades_in_place_without_losing_rows(self):
        # 0.1.0 shipped only ``seen_events``; an intermediate 0.2.0 build had a
        # ``messages`` table without the later columns. Opening either with
        # this build must add the missing tables/columns, keep the old rows and
        # leave the database usable -- no "no such column" on first delivery.
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            raw = sqlite3.connect(path)
            raw.executescript(
                """
                CREATE TABLE seen_events (event_id TEXT PRIMARY KEY, seen_at REAL NOT NULL);
                INSERT INTO seen_events (event_id, seen_at) VALUES ('ev_old', 1.0);
                CREATE TABLE messages (
                    message_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO messages (message_id, status, created_at, updated_at)
                VALUES ('om_old', 'created', 1.0, 1.0);
                """
            )
            raw.commit()
            raw.close()

            store = BridgeStore(path, clock=lambda: 5000.0)
            try:
                # Old row survived, and the mapping still resolves.
                old = store.get_message("om_old")
                self.assertIsNotNone(old)
                self.assertEqual(old.status, STATUS_CREATED)
                self.assertEqual(old.text, "")
                # A new claim works, so the upgraded schema is fully usable.
                self.assertTrue(store.claim_message("om_new", text="新消息", agent="Mika"))
                store.bind_issue("om_new", "issue-1", "RJ-1")
                self.assertEqual(store.message_for_issue("issue-1").message_id, "om_new")
            finally:
                store.close()


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.store = BridgeStore(":memory:")
        self.addCleanup(self.store.close)

    def test_bind_issue_sets_status_and_identifier(self):
        self.store.claim_message("om_1", text="a")
        self.store.bind_issue("om_1", "issue-1", "RJ-1")
        record = self.store.get_message("om_1")
        self.assertEqual(record.status, STATUS_CREATED)
        self.assertEqual(record.issue_id, "issue-1")

    def test_reverse_lookup_by_issue(self):
        self.store.claim_message("om_1", text="a")
        self.store.bind_issue("om_1", "issue-1", "RJ-1")
        self.assertEqual(self.store.message_for_issue("issue-1").message_id, "om_1")
        self.assertIsNone(self.store.message_for_issue("missing"))

    def test_pending_result_disappears_after_relay(self):
        self.store.claim_message("om_1", text="a")
        self.store.bind_issue("om_1", "issue-1", "RJ-1")
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_1"])
        self.assertTrue(self.store.claim_result("om_1", owner="notifier"))
        self.store.mark_result_relayed("om_1")
        self.assertEqual(self.store.pending_results(), [])


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = BridgeStore(":memory:", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)

    def test_due_only_when_time_passed(self):
        outbox_id = self.store.enqueue_reply("om_1", "hello", next_at=1010.0)
        self.assertEqual(self.store.due_outbox(), [])
        self.now[0] = 1011.0
        due = self.store.due_outbox()
        self.assertEqual([row.id for row in due], [outbox_id])

    def test_mark_sent_removes_from_due(self):
        outbox_id = self.store.enqueue_reply("om_1", "hello", next_at=1000.0)
        self.store.mark_outbox_sent(outbox_id)
        self.assertEqual(self.store.due_outbox(), [])
        self.assertEqual(self.store.outbox_counts().get(OUTBOX_SENT), 1)

    def test_retry_moves_next_at_and_counts_attempts(self):
        outbox_id = self.store.enqueue_reply("om_1", "hello", next_at=1000.0)
        self.store.mark_outbox_retry(outbox_id, attempts=1, next_at=1005.0, error="boom")
        self.assertEqual(self.store.due_outbox(), [])
        self.now[0] = 1006.0
        due = self.store.due_outbox()
        self.assertEqual(due[0].attempts, 1)

    def test_failed_is_terminal(self):
        outbox_id = self.store.enqueue_reply("om_1", "hello", next_at=1000.0)
        self.store.mark_outbox_failed(outbox_id, attempts=5, error="perm")
        self.assertEqual(self.store.due_outbox(), [])
        self.assertEqual(self.store.outbox_counts().get(OUTBOX_FAILED), 1)


class UnconditionalReplayTest(unittest.TestCase):
    def test_a_seconds_old_claim_is_still_replayed(self):
        # SIGKILL then 3s restart: the old 300s window silently dropped an
        # acknowledged message, so age must not gate recovery.
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            crashed = BridgeStore(path, clock=lambda: 1000.0)
            crashed.claim_message("om_crash", chat_id="oc_1", text="崩溃前", agent="Mika")
            crashed.close()

            fresh = BridgeStore(path, clock=lambda: 1003.0)
            try:
                rows = fresh.unfinished_messages()
                self.assertEqual([row.message_id for row in rows], ["om_crash"])
            finally:
                fresh.close()

    def test_a_bound_issue_is_never_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            crashed = BridgeStore(path, clock=lambda: 1000.0)
            crashed.claim_message("om_ok", chat_id="oc_1", text="done", agent="Mika")
            crashed.bind_issue("om_ok", "issue-1", "RJ-1")
            crashed.close()

            fresh = BridgeStore(path, clock=lambda: 1003.0)
            try:
                self.assertEqual(fresh.unfinished_messages(), [])
            finally:
                fresh.close()


class SingleInstanceLockTest(unittest.TestCase):
    def test_a_second_instance_is_refused_until_the_first_releases(self):
        from bridge.store import SingleInstanceLock, StoreLockError

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            first = SingleInstanceLock(path)
            first.acquire()
            try:
                with self.assertRaises(StoreLockError):
                    SingleInstanceLock(path).acquire()
            finally:
                first.release()
            # The kernel released the flock, so a fresh process may start.
            again = SingleInstanceLock(path)
            again.acquire()
            again.release()

    def test_in_memory_store_needs_no_lock_file(self):
        from bridge.store import SingleInstanceLock

        lock = SingleInstanceLock(":memory:")
        lock.acquire()
        lock.release()
        self.assertEqual(lock.path, "")


class ResultClaimTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = BridgeStore(":memory:", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)
        self.store.claim_message("om_1", text="a")
        self.store.bind_issue("om_1", "issue-1", "RJ-1")

    def test_fresh_claim_then_relayed_is_terminal(self):
        self.assertTrue(self.store.claim_result("om_1", owner="notifier"))
        self.store.mark_result_relayed("om_1")
        self.assertFalse(self.store.claim_result("om_1", owner="poller"))
        self.assertEqual(self.store.pending_results(), [])

    def test_a_fresh_claim_cannot_be_taken_by_a_second_consumer(self):
        self.assertTrue(self.store.claim_result("om_1", owner="notifier"))
        self.assertFalse(self.store.claim_result("om_1", owner="poller"))

    def test_a_stale_claim_can_be_reclaimed_after_the_timeout(self):
        self.assertTrue(self.store.claim_result("om_1", owner="notifier", claim_timeout=600))
        self.now[0] += 601
        # The expired claim is offered again...
        self.assertEqual([row.message_id for row in self.store.pending_results(claim_timeout=600)], ["om_1"])
        # ...and exactly one new consumer can take it.
        self.assertTrue(self.store.claim_result("om_1", owner="poller", claim_timeout=600))

    def test_release_returns_a_claim_to_pending(self):
        self.assertTrue(self.store.claim_result("om_1", owner="notifier"))
        self.store.release_result("om_1")
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_1"])

    def test_concurrent_claims_have_exactly_one_winner(self):
        import threading

        barrier = threading.Barrier(8)
        results: list[bool] = []
        lock = threading.Lock()

        def claim(index: int) -> None:
            barrier.wait(timeout=5)
            won = self.store.claim_result("om_1", owner=f"c{index}")
            with lock:
                results.append(won)

        threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertEqual(len(results), 8)
        self.assertEqual(sum(1 for won in results if won), 1)


if __name__ == "__main__":
    unittest.main()
