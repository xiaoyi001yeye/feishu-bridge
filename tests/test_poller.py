import unittest

from bridge.core import InboundProcessor
from bridge.multica import IssueStatus
from bridge.poller import IssueStatusPoller
from bridge.replier import DirectReplier
from bridge.store import BridgeStore
from tests.support import FakeFeishu, FakeMultica, RecordingSubmit, make_config, message_event

ISSUE_ID = "11111111-2222-3333-4444-555555555555"


class PollerTest(unittest.TestCase):
    def setUp(self):
        self.store = BridgeStore(":memory:")
        self.addCleanup(self.store.close)
        self.feishu = FakeFeishu()
        self.multica = FakeMultica()
        self.submit = RecordingSubmit()
        self.processor = InboundProcessor(
            make_config(),
            self.multica,
            self.store,
            replier=DirectReplier(self.feishu),
            submit=self.submit,
        )
        self.addCleanup(self.processor.close)
        self.processor.accept_envelope(message_event())
        self.submit.run_all()
        self.poller = IssueStatusPoller(self.store, self.multica, self.processor)

    def status(self, state: str) -> None:
        self.multica.issues[ISSUE_ID] = IssueStatus(
            id=ISSUE_ID, identifier="RJ-999", status=state, url="https://multica.test/issues/111"
        )

    def test_in_progress_is_released_and_not_relayed(self):
        self.assertEqual(self.poller.tick(), 0)
        self.assertEqual(len(self.feishu.replies), 2)  # ack + created
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_in_1"])

    def test_done_relays_status_once(self):
        self.status("done")
        self.assertEqual(self.poller.tick(), 1)
        last = self.feishu.replies[-1]
        self.assertEqual(last[0], "om_in_1")
        self.assertIn("RJ-999", last[1])
        self.assertIn("已结束", last[1])
        self.assertEqual(self.poller.tick(), 0)  # never twice

    def test_in_review_uses_review_wording_not_ended(self):
        self.status("in_review")
        self.assertEqual(self.poller.tick(), 1)
        body = self.feishu.replies[-1][1]
        self.assertIn("已移交评审", body)
        self.assertNotIn("已结束", body)

    def test_poller_never_reads_issue_comments(self):
        # Relaying the actual conclusion is the push-mode notifier's job; the
        # fallback must not spend a second CLI call or post a partial answer.
        self.status("done")
        self.multica.conclusions[ISSUE_ID] = "这段结论不应由兜底轮询投递"

        def forbidden(issue_id: str) -> str:
            raise AssertionError("the fallback poller must not fetch comments")

        self.multica.get_last_comment = forbidden
        self.assertEqual(self.poller.tick(), 1)
        body = self.feishu.replies[-1][1]
        self.assertNotIn("这段结论不应由兜底轮询投递", body)
        self.assertIn("RJ-999", body)

    def test_cancelled_relays_the_status_and_url(self):
        self.status("cancelled")
        self.assertEqual(self.poller.tick(), 1)
        body = self.feishu.replies[-1][1]
        self.assertIn("已结束", body)
        self.assertIn("cancelled", body)
        self.assertIn("https://multica.test/issues/111", body)

    def test_status_announcement_keeps_the_result_pending(self):
        self.status("done")
        self.assertEqual(self.poller.tick(), 1)
        record = self.store.get_message("om_in_1")
        # The status must not close the result: /internal/reply still owes the
        # real conclusion and must remain able to deliver it.
        self.assertEqual(record.result_relayed, 0)
        self.assertEqual(record.result_state, "pending")
        self.assertEqual(record.status_relayed_status, "done")
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_in_1"])

    def test_same_status_two_ticks_is_announced_once(self):
        self.status("in_review")
        self.assertEqual(self.poller.tick(), 1)
        self.assertEqual(self.poller.tick(), 0)
        posted = [r[1] for r in self.feishu.replies if "已移交评审" in r[1]]
        self.assertEqual(len(posted), 1, "the same status must not be re-announced")

    def test_same_status_three_ticks_is_announced_once(self):
        # The de-duplication must survive repeated ticks: a skipped row is
        # stamped and moved to the tail, never posted again.
        self.status("in_review")
        self.assertEqual(self.poller.tick(), 1)
        self.assertEqual(self.poller.tick(), 0)
        self.assertEqual(self.poller.tick(), 0)
        posted = [r[1] for r in self.feishu.replies if "已移交评审" in r[1]]
        self.assertEqual(len(posted), 1, "three ticks must still post exactly one status")

    def test_in_review_to_done_announces_the_new_status(self):
        self.status("in_review")
        self.assertEqual(self.poller.tick(), 1)
        self.status("done")
        self.assertEqual(self.poller.tick(), 1)
        in_review = [r[1] for r in self.feishu.replies if "已移交评审" in r[1]]
        done = [r[1] for r in self.feishu.replies if "已结束" in r[1]]
        self.assertEqual(len(in_review), 1)
        self.assertEqual(len(done), 1)
        self.assertEqual(self.store.get_message("om_in_1").status_relayed_status, "done")

    def test_a_row_claimed_by_the_notifier_is_skipped(self):
        self.status("done")
        self.assertTrue(self.store.claim_result("om_in_1", owner="notifier"))
        before = len(self.feishu.replies)
        self.assertEqual(self.poller.tick(), 0)
        self.assertEqual(len(self.feishu.replies), before)

    def test_cli_error_does_not_abort_the_tick(self):
        class BrokenMultica(FakeMultica):
            def get_issue(self, issue_id):
                raise RuntimeError("cli down")

        poller = IssueStatusPoller(self.store, BrokenMultica(), self.processor)
        self.assertEqual(poller.tick(), 0)
        # The row is released, not parked as claimed forever.
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_in_1"])


class RecordingMultica(FakeMultica):
    """FakeMultica that records every ``get_issue`` call, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.get_issue_calls: list[str] = []

    def get_issue(self, issue_id: str) -> IssueStatus:
        self.get_issue_calls.append(issue_id)
        return super().get_issue(issue_id)


class PollerStarvationTest(unittest.TestCase):
    """A backlog of already-announced rows must never stall the queue.

    ``pending_results`` is windowed by ``LIMIT``; if announced rows kept their
    old ``updated_at`` they would occupy that window forever and the fallback
    poller would silently stop processing new tasks.
    """

    LIMIT = 20

    def setUp(self):
        import itertools

        # Strictly increasing by a small step so rows keep a stable, distinct
        # order without the claim timeout ever elapsing mid-test.
        self._ticks = itertools.count(1000.0, 0.001)
        self.store = BridgeStore(":memory:", clock=lambda: next(self._ticks))
        self.addCleanup(self.store.close)
        self.feishu = FakeFeishu()
        self.multica = RecordingMultica()
        self.processor = InboundProcessor(
            make_config(),
            self.multica,
            self.store,
            replier=DirectReplier(self.feishu),
            submit=RecordingSubmit(),
        )
        self.addCleanup(self.processor.close)
        self.poller = IssueStatusPoller(self.store, self.multica, self.processor)

    def bind(self, index: int, status: str = "done") -> str:
        message_id = f"om_bulk_{index}"
        issue_id = f"issue-{index}"
        self.store.claim_message(message_id, chat_id="oc_bulk", text="x", agent="Mika")
        self.store.bind_issue(message_id, issue_id, f"RJ-{index}")
        self.multica.issues[issue_id] = IssueStatus(
            id=issue_id, identifier=f"RJ-{index}", status=status, url=""
        )
        return message_id

    def test_the_21st_row_and_later_are_still_processed(self):
        for index in range(1, 26):
            self.bind(index)

        self.assertEqual(self.poller.tick(limit=self.LIMIT), 20)
        self.multica.get_issue_calls.clear()
        # The second tick must reach rows 21..25 instead of re-reading 1..20.
        # Announced rows only fill spare window slots, so they come after the
        # never-announced ones.
        self.assertEqual(self.poller.tick(limit=self.LIMIT), 5)
        self.assertEqual(
            self.multica.get_issue_calls[:5],
            [f"issue-{index}" for index in range(21, 26)],
        )

    def test_a_new_task_is_not_starved_by_announced_rows(self):
        for index in range(1, 26):
            self.bind(index)
        self.assertEqual(self.poller.tick(limit=self.LIMIT), 20)
        self.assertEqual(self.poller.tick(limit=self.LIMIT), 5)

        self.bind(26)  # a brand-new task arrives after the backlog
        self.multica.get_issue_calls.clear()
        self.assertEqual(self.poller.tick(limit=self.LIMIT), 1)
        self.assertEqual(self.multica.get_issue_calls[0], "issue-26")


if __name__ == "__main__":
    unittest.main()
