import tempfile
import unittest
from unittest import mock
from pathlib import Path

from bridge.core import ACK_TEXT, InboundProcessor
from bridge.multica import MulticaError
from bridge.replier import DirectReplier
from bridge.store import BridgeStore
from tests.support import (
    FakeFeishu,
    FakeMultica,
    RecordingSubmit,
    make_config,
    message_event,
    mentions_for,
)


def post_content(rows, title=""):
    import json

    return json.dumps({"title": title, "content": rows}, ensure_ascii=False)


class CoreTestCase(unittest.TestCase):
    def make_processor(self, *, config=None, feishu=None, multica=None, store=None, submit=None):
        self.config = config or make_config()
        self.feishu = feishu if feishu is not None else FakeFeishu()
        self.multica = multica if multica is not None else FakeMultica()
        self.store = store if store is not None else BridgeStore(":memory:")
        self.submit = submit if submit is not None else RecordingSubmit()
        processor = InboundProcessor(
            self.config,
            self.multica,
            self.store,
            replier=DirectReplier(self.feishu),
            submit=self.submit,
            chat_share_link="https://feishu.test/chat",
        )
        self.addCleanup(processor.close)
        self.addCleanup(self.store.close)
        return processor


class GateTest(CoreTestCase):
    def test_accepts_group_message_that_mentions_the_bot(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(text="@_user_1 后端 查一下告警"))
        self.assertTrue(result.accepted)
        self.assertEqual(len(self.submit.jobs), 1)
        job = self.submit.jobs[0][1]
        self.assertEqual(job["text"], "后端 查一下告警")
        self.assertEqual(job["agent"], "Mika")

    def test_message_without_mention_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(mentions=[]))
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "not addressed to bot")
        self.assertEqual(self.submit.jobs, [])

    def test_mentioning_someone_else_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(mentions=mentions_for(bot=False)))
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "not addressed to bot")

    def test_mention_requirement_can_be_disabled(self):
        processor = self.make_processor(config=make_config(FEISHU_REQUIRE_BOT_MENTION="false"))
        result = processor.accept_envelope(message_event(mentions=[], text="直接说"))
        self.assertTrue(result.accepted)

    def test_bot_own_message_is_ignored(self):
        processor = self.make_processor()
        payload = message_event()
        payload["event"]["sender"]["sender_type"] = "app"
        self.assertFalse(processor.accept_envelope(payload).accepted)
        self.assertEqual(self.submit.jobs, [])

    def test_message_from_the_bot_open_id_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(open_id="ou_bot"))
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "bot message ignored")

    def test_non_whitelisted_chat_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(chat_id="oc_elsewhere"))
        self.assertEqual(result.reason, "chat not allowed")
        self.assertEqual(self.submit.jobs, [])

    def test_direct_message_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(chat_type="p2p"))
        self.assertEqual(result.reason, "not a group message")

    def test_unsupported_type_is_replied(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event(message_type="image", content='{"image_key":"x"}'))
        self.assertEqual(result.reason, "unsupported message type")
        self.assertEqual(len(self.feishu.replies), 1)
        self.assertIn("文本", self.feishu.replies[0][1])

    def test_empty_text_is_replied(self):
        processor = self.make_processor()
        result = processor.accept_envelope(
            message_event(text="@_user_1", mentions=mentions_for(True))
        )
        self.assertEqual(result.reason, "empty text")
        self.assertEqual(len(self.feishu.replies), 1)

    def test_other_event_type_is_ignored(self):
        processor = self.make_processor()
        result = processor.accept_envelope(
            {"header": {"event_id": "e", "event_type": "im.chat.updated_v1"}, "event": {}}
        )
        self.assertEqual(result.reason, "ignored event type")


class IdempotencyTest(CoreTestCase):
    def test_same_message_id_is_only_scheduled_once(self):
        processor = self.make_processor()
        first = processor.accept_envelope(message_event(event_id="ev_1"))
        second = processor.accept_envelope(message_event(event_id="ev_2"))
        self.assertTrue(first.accepted)
        self.assertEqual(second.reason, "duplicate")
        self.assertEqual(len(self.submit.jobs), 1)

    def test_restart_does_not_duplicate_an_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            first_store = BridgeStore(path)
            first_submit = RecordingSubmit()
            first = InboundProcessor(
                make_config(), FakeMultica(), first_store, replier=DirectReplier(FakeFeishu()), submit=first_submit
            )
            self.assertTrue(first.accept_envelope(message_event()).accepted)
            first_submit.run_all()
            first.close()
            first_store.close()

            second_store = BridgeStore(path)
            second_submit = RecordingSubmit()
            second_feishu = FakeFeishu()
            second_multica = FakeMultica()
            second = InboundProcessor(
                make_config(), second_multica, second_store, replier=DirectReplier(second_feishu), submit=second_submit
            )
            self.addCleanup(second.close)
            self.addCleanup(second_store.close)

            # Feishu re-delivers after the restart.
            result = second.accept_envelope(message_event(event_id="ev_after_restart"))
            self.assertEqual(result.reason, "duplicate")
            self.assertEqual(second_submit.jobs, [])
            self.assertEqual(second_multica.calls, [])
            # And startup recovery must not replay a bound issue either.
            self.assertEqual(second.resume_unfinished(), 0)


class ProcessingTest(CoreTestCase):
    def test_acknowledges_before_creating_the_issue(self):
        order = []

        class OrderedFeishu(FakeFeishu):
            def reply_to_message(self, message_id, text):
                order.append(("reply", text))
                return super().reply_to_message(message_id, text)

        class OrderedMultica(FakeMultica):
            def create_issue(self, title, description, assignee=None, **kwargs):
                order.append(("create", title))
                return super().create_issue(title, description, assignee, **kwargs)

        feishu = OrderedFeishu()
        processor = self.make_processor(feishu=feishu, multica=OrderedMultica())
        processor.accept_envelope(message_event())
        self.submit.run_all()

        self.assertEqual(order[0][0], "reply")
        self.assertEqual(order[0][1], ACK_TEXT)
        self.assertEqual(order[1][0], "create")
        self.assertEqual(self.feishu.replies[1][0], "om_in_1")
        self.assertIn("RJ-999", self.feishu.replies[1][1])

    def test_title_is_first_line_and_description_carries_traceability(self):
        processor = self.make_processor()
        processor.accept_envelope(
            message_event(text="@_user_1 帮我查告警\n详细信息第二行\n第三行")
        )
        self.submit.run_all()
        call = self.multica.calls[0]
        self.assertEqual(call["title"], "帮我查告警")
        self.assertIn("详细信息第二行", call["description"])
        self.assertIn("om_in_1", call["description"])
        self.assertIn("ou_user", call["description"])
        self.assertIn("https://applink.feishu.cn/client/message/link/open?message_id=om_in_1", call["description"])

    def test_cli_failure_is_reported_in_the_thread(self):
        processor = self.make_processor(
            multica=FakeMultica(fail=MulticaError("multica issue create failed (exit 1): no token"))
        )
        processor.accept_envelope(message_event())
        self.submit.run_all()
        self.assertEqual(len(self.feishu.replies), 2)
        self.assertIn("创建任务失败", self.feishu.replies[1][1])
        self.assertIn("no token", self.feishu.replies[1][1])
        self.assertEqual(self.store.get_message("om_in_1").status, "failed")

    def test_post_message_is_parsed(self):
        processor = self.make_processor()
        content = post_content(
            [
                [
                    {"tag": "at", "user_id": "@_user_1"},
                    {"tag": "text", "text": " 看一下发布单"},
                ],
                [
                    {"tag": "text", "text": "链接："},
                    {"tag": "a", "text": "发布单", "href": "https://example.test/1"},
                ],
            ]
        )
        result = processor.accept_envelope(
            message_event(message_type="post", content=content, text="")
        )
        self.assertTrue(result.accepted)
        job = self.submit.jobs[0][1]
        self.assertEqual(job["text"], "看一下发布单\n链接：发布单")
        self.submit.run_all()
        self.assertEqual(self.multica.calls[0]["title"], "看一下发布单")

    def test_ack_failure_does_not_block_issue_creation(self):
        feishu = FakeFeishu()
        feishu.reply_failures = 1
        processor = self.make_processor(feishu=feishu)
        processor.accept_envelope(message_event())
        self.submit.run_all()
        self.assertEqual(len(self.multica.calls), 1)
        self.assertEqual(len(feishu.replies), 1)
        self.assertIn("RJ-999", feishu.replies[0][1])


class RecoveryTest(CoreTestCase):
    def test_unfinished_message_is_replayed_on_boot(self):
        now = [1000.0]
        store = BridgeStore(":memory:", clock=lambda: now[0])
        self.addCleanup(store.close)
        store.claim_message("om_crash", chat_id="oc_chat_one", sender_open_id="ou_user", text="崩溃前的消息", agent="Mika")
        now[0] = 2000.0  # past the stale window, as after a restart

        submit = RecordingSubmit()
        processor = InboundProcessor(
            make_config(), FakeMultica(), store, replier=DirectReplier(FakeFeishu()), submit=submit
        )
        self.addCleanup(processor.close)
        self.assertEqual(processor.resume_unfinished(), 1)
        submit.run_all()
        self.assertEqual(len(submit.jobs), 1)


class InFlightTest(CoreTestCase):
    """A slow issue create must never let a redelivery create a second issue."""

    def test_redelivery_while_in_flight_is_a_duplicate_even_past_the_stale_window(self):
        now = [1000.0]
        store = BridgeStore(":memory:", clock=lambda: now[0])
        submit = RecordingSubmit()
        multica = FakeMultica()
        processor = InboundProcessor(
            make_config(), multica, store, replier=DirectReplier(FakeFeishu()), submit=submit
        )
        self.addCleanup(processor.close)
        self.addCleanup(store.close)

        self.assertTrue(processor.accept_envelope(message_event(event_id="ev_1")).accepted)
        self.assertTrue(processor.in_flight("om_in_1"))

        # The CLI is still running five minutes later; Feishu re-pushes.
        now[0] += 5000
        redelivery = processor.accept_envelope(message_event(event_id="ev_2"))
        self.assertEqual(redelivery.reason, "duplicate")
        self.assertEqual(len(submit.jobs), 1)

        submit.run_all()
        self.assertEqual(len(multica.calls), 1)

    def test_in_flight_marker_is_cleared_after_processing(self):
        processor = self.make_processor()
        processor.accept_envelope(message_event())
        self.assertTrue(processor.in_flight("om_in_1"))
        self.submit.run_all()
        self.assertFalse(processor.in_flight("om_in_1"))

    def test_in_flight_marker_is_cleared_when_the_cli_fails(self):
        processor = self.make_processor(multica=FakeMultica(fail=MulticaError("boom")))
        processor.accept_envelope(message_event())
        self.submit.run_all()
        self.assertFalse(processor.in_flight("om_in_1"))

    def test_restart_reclaims_a_stale_claim_and_creates_one_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            crashed = BridgeStore(path, clock=lambda: 1000.0)
            crashed.claim_message("om_in_1", chat_id="oc_chat_one", text="崩溃前", agent="Mika")
            crashed.close()

            store = BridgeStore(path, clock=lambda: 9000.0)
            self.addCleanup(store.close)
            multica = FakeMultica()
            submit = RecordingSubmit()
            processor = InboundProcessor(
                make_config(), multica, store, replier=DirectReplier(FakeFeishu()), submit=submit
            )
            self.addCleanup(processor.close)

            # Feishu re-delivers first (the fresh process may reclaim it)...
            self.assertTrue(processor.accept_envelope(message_event(event_id="ev_2")).accepted)
            # ...and the boot recovery must not queue it a second time.
            self.assertEqual(processor.resume_unfinished(), 0)
            self.assertEqual(len(submit.jobs), 1)
            submit.run_all()
            self.assertEqual(len(multica.calls), 1)

    def test_resume_skips_a_message_already_in_flight(self):
        now = [1000.0]
        store = BridgeStore(":memory:", clock=lambda: now[0])
        self.addCleanup(store.close)
        store.claim_message("om_crash", chat_id="oc_chat_one", text="崩溃前", agent="Mika")
        now[0] = 9000.0

        submit = RecordingSubmit()
        processor = InboundProcessor(
            make_config(), FakeMultica(), store, replier=DirectReplier(FakeFeishu()), submit=submit
        )
        self.addCleanup(processor.close)
        self.assertTrue(processor._begin("om_crash"))
        self.assertEqual(processor.resume_unfinished(), 0)
        self.assertEqual(submit.jobs, [])


class ConcurrentDeliveryTest(unittest.TestCase):
    """Eight threads pushing the same message must create exactly one issue."""

    def test_concurrent_redelivery_creates_one_issue(self):
        import threading

        release = threading.Event()

        class BlockingMultica(FakeMultica):
            def __init__(self):
                super().__init__()
                self.started = threading.Event()
                self.created = 0

            def create_issue(self, title, description, assignee=None, **kwargs):
                self.started.set()
                release.wait(timeout=10)
                self.created += 1
                return super().create_issue(title, description, assignee, **kwargs)

        store = BridgeStore(":memory:")
        multica = BlockingMultica()
        processor = InboundProcessor(
            make_config(), multica, store, replier=DirectReplier(FakeFeishu()), max_workers=4
        )
        self.addCleanup(processor.close)
        self.addCleanup(store.close)

        results = []
        results_lock = threading.Lock()

        def deliver(index: int) -> None:
            result = processor.accept_envelope(message_event(event_id=f"ev_{index}"))
            with results_lock:
                results.append(result)

        first = threading.Thread(target=deliver, args=(0,))
        first.start()
        self.assertTrue(multica.started.wait(timeout=5), "the first delivery never started working")

        others = [threading.Thread(target=deliver, args=(i,)) for i in range(1, 8)]
        for thread in others:
            thread.start()
        for thread in others:
            thread.join(timeout=5)

        release.set()
        first.join(timeout=10)
        processor.close()

        self.assertEqual(len(results), 8)
        self.assertEqual(sum(1 for result in results if result.accepted), 1)
        self.assertEqual(multica.created, 1)


class ResultRelayTest(CoreTestCase):
    def test_relay_by_issue_id_uses_the_stored_mapping(self):
        processor = self.make_processor()
        processor.accept_envelope(message_event())
        self.submit.run_all()
        self.assertTrue(processor.relay_result(issue_id="11111111-2222-3333-4444-555555555555", text="结果到了"))
        self.assertEqual(self.feishu.replies[-1], ("om_in_1", "结果到了"))

    def test_relay_without_a_known_message_fails_loudly(self):
        processor = self.make_processor()
        self.assertFalse(processor.relay_result(issue_id="missing", text="结果"))


class FastRestartReplayTest(unittest.TestCase):
    """B1: SIGKILL then a fast restart must not drop an acknowledged message."""

    def _crashed_store(self, tmp, now):
        path = str(Path(tmp) / "state.db")
        store = BridgeStore(path, clock=lambda: now[0])
        store.claim_message(
            "om_crash",
            chat_id="oc_chat_one",
            sender_open_id="ou_user",
            text="@_user_1 崩溃前",
            agent="Mika",
        )
        store.close()
        return path

    def test_three_second_restart_replays_exactly_one_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._crashed_store(tmp, [1000.0])
            store = BridgeStore(path, clock=lambda: 1003.0)
            feishu = FakeFeishu()
            multica = FakeMultica()
            submit = RecordingSubmit()
            processor = InboundProcessor(
                make_config(), multica, store, replier=DirectReplier(feishu), submit=submit
            )
            self.addCleanup(processor.close)
            self.addCleanup(store.close)

            self.assertEqual(processor.resume_unfinished(), 1)
            submit.run_all()
            self.assertEqual(len(multica.calls), 1)
            self.assertTrue(store.get_message("om_crash").issue_id)

    def test_immediate_redelivery_during_replay_is_a_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._crashed_store(tmp, [1000.0])
            store = BridgeStore(path, clock=lambda: 1003.0)
            multica = FakeMultica()
            submit = RecordingSubmit()
            processor = InboundProcessor(
                make_config(), multica, store, replier=DirectReplier(FakeFeishu()), submit=submit
            )
            self.addCleanup(processor.close)
            self.addCleanup(store.close)

            self.assertEqual(processor.resume_unfinished(), 1)
            # Feishu pushes the same message again right after boot.
            redelivery = processor.accept_envelope(message_event(message_id="om_crash"))
            self.assertEqual(redelivery.reason, "duplicate")
            submit.run_all()
            self.assertEqual(len(multica.calls), 1)

    def test_immediate_redelivery_after_replay_bound_the_issue_is_a_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._crashed_store(tmp, [1000.0])
            store = BridgeStore(path, clock=lambda: 1003.0)
            multica = FakeMultica()
            submit = RecordingSubmit()
            processor = InboundProcessor(
                make_config(), multica, store, replier=DirectReplier(FakeFeishu()), submit=submit
            )
            self.addCleanup(processor.close)
            self.addCleanup(store.close)

            self.assertEqual(processor.resume_unfinished(), 1)
            submit.run_all()
            redelivery = processor.accept_envelope(message_event(message_id="om_crash"))
            self.assertEqual(redelivery.reason, "duplicate")
            self.assertEqual(len(multica.calls), 1)


class ShutdownTest(CoreTestCase):
    def make_rejecting_processor(self):
        class RejectingSubmit:
            def __call__(self, *args, **kwargs):
                raise RuntimeError("cannot schedule new futures after shutdown")

        self.config = make_config()
        self.feishu = FakeFeishu()
        self.store = BridgeStore(":memory:")
        self.submit = RejectingSubmit()
        processor = InboundProcessor(
            self.config,
            FakeMultica(),
            self.store,
            replier=DirectReplier(self.feishu),
            submit=self.submit,
        )
        self.addCleanup(processor.close)
        self.addCleanup(self.store.close)
        return processor

    def test_submit_runtime_error_is_replayable_and_replied(self):
        processor = self.make_rejecting_processor()
        result = processor.accept_envelope(message_event())
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "bridge is shutting down")

        record = self.store.get_message("om_in_1")
        self.assertIsNotNone(record)
        self.assertNotEqual(record.status, "failed", "a shutdown race is not a task failure")
        self.assertEqual([row.message_id for row in self.store.unfinished_messages()], ["om_in_1"])
        self.assertIn("服务正在重启", self.feishu.replies[-1][1])

    def test_begin_shutdown_rejects_new_messages_without_claiming(self):
        processor = self.make_processor()
        processor.begin_shutdown()
        result = processor.accept_envelope(message_event())
        self.assertEqual(result.reason, "bridge is shutting down")
        self.assertIsNone(self.store.get_message("om_in_1"))
        self.assertEqual(self.submit.jobs, [])


class PreludeGuardTest(CoreTestCase):
    def test_an_unexpected_exception_replies_and_keeps_the_row_replayable(self):
        processor = self.make_processor()
        processor.accept_envelope(message_event())
        with mock.patch("bridge.core.build_description", side_effect=ValueError("bad template")):
            self.submit.run_all()

        record = self.store.get_message("om_in_1")
        self.assertIsNotNone(record)
        self.assertNotEqual(record.status, "failed")
        self.assertEqual([row.message_id for row in self.store.unfinished_messages()], ["om_in_1"])
        self.assertIn("处理任务时出错", self.feishu.replies[-1][1])
        self.assertEqual(self.multica.calls, [])


class TransportAckTest(CoreTestCase):
    def test_ack_is_sent_before_the_pool_runs(self):
        processor = self.make_processor()
        result = processor.accept_envelope(message_event())
        self.assertTrue(result.accepted)
        # RecordingSubmit never runs the job: the receipt must already exist.
        self.assertEqual(self.feishu.replies[0], ("om_in_1", ACK_TEXT))
        self.assertEqual(len(self.submit.jobs), 1)
        self.assertEqual(self.store.get_message("om_in_1").status, "processing")


class SaturatedPoolAckTest(unittest.TestCase):
    def test_a_full_pool_does_not_delay_the_receipt(self):
        import threading

        started = threading.Event()
        release = threading.Event()

        class BlockingMultica(FakeMultica):
            def create_issue(self, title, description, assignee=None, **kwargs):
                started.set()
                release.wait(timeout=5)
                return super().create_issue(title, description, assignee, **kwargs)

        feishu = FakeFeishu()
        store = BridgeStore(":memory:")
        processor = InboundProcessor(
            make_config(),
            BlockingMultica(),
            store,
            replier=DirectReplier(feishu),
            max_workers=1,
        )
        self.addCleanup(store.close)
        try:
            first = processor.accept_envelope(message_event(message_id="om_slow"))
            self.assertTrue(first.accepted)
            self.assertTrue(started.wait(timeout=5), "the single worker never started")

            # The only worker is blocked inside a slow CLI call. The next
            # message must still be acknowledged synchronously on the
            # transport thread instead of waiting for a free worker.
            second = processor.accept_envelope(message_event(message_id="om_fast"))
            self.assertTrue(second.accepted)
            self.assertIn(("om_fast", ACK_TEXT), feishu.replies)
        finally:
            release.set()
            processor.close()


class MentionOpenIdTest(CoreTestCase):
    def test_a_different_bot_mention_is_not_this_bot(self):
        processor = self.make_processor()
        mentions = [
            {
                "key": "@_user_1",
                "name": "另一个机器人",
                "mentioned_type": "bot",
                "id": {"open_id": "ou_other_bot"},
            }
        ]
        result = processor.accept_envelope(message_event(mentions=mentions))
        self.assertEqual(result.reason, "not addressed to bot")
        self.assertEqual(self.submit.jobs, [])

    def test_open_id_wins_even_without_mentioned_type(self):
        processor = self.make_processor()
        mentions = [{"key": "@_user_1", "name": "小飞", "id": {"open_id": "ou_bot"}}]
        result = processor.accept_envelope(message_event(mentions=mentions))
        self.assertTrue(result.accepted)


if __name__ == "__main__":
    unittest.main()
