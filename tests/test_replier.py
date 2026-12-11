import unittest

from bridge.feishu import FeishuError
from bridge.replier import DirectReplier, OutboxReplier
from bridge.store import BridgeStore
from tests.support import FakeFeishu


class OutboxReplierTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = BridgeStore(":memory:", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)

    def make_replier(self, feishu, max_attempts=3, base_delay=2.0):
        return OutboxReplier(
            feishu,
            self.store,
            max_attempts=max_attempts,
            base_delay=base_delay,
            clock=lambda: self.now[0],
        )

    def test_immediate_success_is_not_queued(self):
        feishu = FakeFeishu()
        replier = self.make_replier(feishu)
        self.assertTrue(replier.reply("om_1", "已受理"))
        self.assertEqual(feishu.replies, [("om_1", "已受理")])
        self.assertEqual(self.store.outbox_counts(), {})

    def test_failure_is_queued_not_lost(self):
        feishu = FakeFeishu()
        feishu.reply_failures = 1
        replier = self.make_replier(feishu)
        self.assertFalse(replier.reply("om_1", "已受理"))
        self.assertEqual(feishu.replies, [])
        self.assertEqual(self.store.outbox_counts().get("pending"), 1)

    def test_drain_retries_and_marks_sent(self):
        feishu = FakeFeishu()
        feishu.reply_failures = 1
        replier = self.make_replier(feishu)
        replier.reply("om_1", "已受理")
        self.now[0] += 3
        self.assertEqual(replier.drain(), 1)
        self.assertEqual(feishu.replies, [("om_1", "已受理")])
        self.assertEqual(self.store.outbox_counts().get("sent"), 1)

    def test_retry_backoff_grows_then_gives_up(self):
        feishu = FakeFeishu()
        feishu.reply_failures = 10
        replier = self.make_replier(feishu, max_attempts=2, base_delay=2.0)
        replier.reply("om_1", "已受理")  # queued

        self.now[0] += 3
        self.assertEqual(replier.drain(), 0)  # attempt 1 fails, next in 2s
        self.now[0] += 3
        self.assertEqual(replier.drain(), 0)  # attempt 2 hits the cap
        self.assertEqual(self.store.outbox_counts().get("failed"), 1)
        self.assertEqual(replier.drain(), 0)

    def test_nothing_due_is_a_noop(self):
        replier = self.make_replier(FakeFeishu())
        self.assertEqual(replier.drain(), 0)


class DirectReplierTest(unittest.TestCase):
    def test_raises_on_failure(self):
        feishu = FakeFeishu()
        feishu.reply_failures = 1
        with self.assertRaises(FeishuError):
            DirectReplier(feishu).reply("om_1", "x")


if __name__ == "__main__":
    unittest.main()
