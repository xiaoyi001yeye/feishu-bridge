import json
import time
import unittest

from bridge.crypto import compute_signature, encrypt_payload
from bridge.feishu import FeishuError
from bridge.service import FeishuBridgeService
from bridge.multica import IssueStatus, MulticaError
from tests.support import (
    FakeFeishu,
    FakeMultica,
    FakeStore,
    RecordingSubmit,
    make_config,
    message_event,
)


class ServiceTestCase(unittest.TestCase):
    def make_service(self, config=None, feishu=None, multica=None, submit=None, store=None, replier=None):
        self.config = config or make_config()
        self.feishu = feishu if feishu is not None else FakeFeishu()
        self.multica = multica if multica is not None else FakeMultica()
        self.store = store if store is not None else FakeStore()
        self.submit = submit if submit is not None else RecordingSubmit()
        service = FeishuBridgeService(
            self.config,
            feishu=self.feishu,
            multica=self.multica,
            store=self.store,
            submit=self.submit,
            chat_share_link="https://feishu.test/chat",
            replier=replier,
        )
        self.addCleanup(service.close)
        return service

    def post_event(self, service, payload, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return service.handle_event(body, headers or {})


class EventVerificationTest(ServiceTestCase):
    def test_url_verification_echoes_challenge(self):
        service = self.make_service()
        result = self.post_event(service, {"type": "url_verification", "challenge": "c-123", "token": "verify-token"})
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, {"challenge": "c-123"})

    def test_url_verification_rejects_wrong_token(self):
        service = self.make_service()
        result = self.post_event(service, {"type": "url_verification", "challenge": "c", "token": "nope"})
        self.assertEqual(result.status, 403)

    def test_event_with_wrong_header_token_is_rejected(self):
        service = self.make_service()
        result = self.post_event(service, message_event(token="wrong"))
        self.assertEqual(result.status, 401)
        self.assertEqual(self.submit.jobs, [])

    def test_invalid_json_is_rejected(self):
        service = self.make_service()
        result = service.handle_event(b"{not json", {})
        self.assertEqual(result.status, 400)

    def test_empty_body_is_rejected(self):
        service = self.make_service()
        self.assertEqual(service.handle_event(b"", {}).status, 400)

    def test_oversized_body_is_rejected(self):
        service = self.make_service()
        result = service.handle_event(b"x" * (1024 * 1024 + 1), {})
        self.assertEqual(result.status, 413)

    def test_unsupported_event_type_is_acknowledged_and_ignored(self):
        service = self.make_service()
        payload = {"header": {"event_id": "ev_x", "event_type": "im.chat.updated_v1", "token": "verify-token"}}
        result = self.post_event(service, payload)
        self.assertEqual(result.status, 200)
        self.assertEqual(self.submit.jobs, [])


class EncryptedEventTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service(config=make_config(FEISHU_ENCRYPT_KEY="enc-key"))

    def _signed(self, payload, timestamp=None, nonce="n1", key="enc-key"):
        body = json.dumps(payload).encode("utf-8")
        timestamp = str(int(time.time())) if timestamp is None else timestamp
        signature = compute_signature(timestamp, nonce, key, body)
        headers = {
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": signature,
        }
        return body, headers

    def test_encrypted_url_verification(self):
        body, headers = self._signed({"encrypt": encrypt_payload({"type": "url_verification", "challenge": "c9", "token": "verify-token"}, "enc-key")})
        result = self.service.handle_event(body, headers)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["challenge"], "c9")

    def test_missing_signature_is_rejected(self):
        body, _ = self._signed({"encrypt": encrypt_payload({"type": "url_verification", "challenge": "c9", "token": "verify-token"}, "enc-key")})
        self.assertEqual(self.service.handle_event(body, {}).status, 401)

    def test_stale_timestamp_is_rejected(self):
        old = str(int(time.time()) - 3600)
        body, headers = self._signed(
            {"encrypt": encrypt_payload({"type": "url_verification", "challenge": "c9", "token": "verify-token"}, "enc-key")},
            timestamp=old,
        )
        self.assertEqual(self.service.handle_event(body, headers).status, 401)

    def test_encrypted_message_dispatches(self):
        body, headers = self._signed({"encrypt": encrypt_payload(message_event(text="后端接口报错"), "enc-key")})
        result = self.service.handle_event(body, headers)
        self.assertEqual(result.status, 200)
        self.assertEqual(len(self.submit.jobs), 1)
        self.assertEqual(self.submit.jobs[0][1]["agent"], "Mika")


class FilteringTest(ServiceTestCase):
    def test_duplicate_event_is_not_dispatched_twice(self):
        service = self.make_service()
        payload = message_event(event_id="ev_dup")
        self.assertEqual(self.post_event(service, payload).body.get("msg"), None)
        second = self.post_event(service, payload)
        self.assertEqual(second.status, 200)
        self.assertEqual(second.body["msg"], "duplicate")
        self.assertEqual(len(self.submit.jobs), 1)

    def test_unknown_chat_is_ignored(self):
        service = self.make_service()
        result = self.post_event(service, message_event(chat_id="oc_unknown"))
        self.assertEqual(result.status, 200)
        self.assertEqual(self.submit.jobs, [])

    def test_sender_whitelist_is_enforced(self):
        service = self.make_service(config=make_config(FEISHU_ALLOWED_OPEN_IDS="ou_boss"))
        self.post_event(service, message_event(open_id="ou_stranger", message_id="om_s1"))
        self.assertEqual(self.submit.jobs, [])
        self.post_event(service, message_event(open_id="ou_boss", message_id="om_s2", event_id="ev_2"))
        self.assertEqual(len(self.submit.jobs), 1)

    def test_bot_messages_are_ignored(self):
        service = self.make_service()
        payload = message_event()
        payload["event"]["sender"]["sender_type"] = "app"
        self.post_event(service, payload)
        self.assertEqual(self.submit.jobs, [])

    def test_non_text_message_gets_polite_reply(self):
        service = self.make_service()
        self.post_event(service, message_event(message_type="image"))
        self.assertEqual(self.submit.jobs, [])
        self.assertEqual(len(self.feishu.replies), 1)
        self.assertIn("文本", self.feishu.replies[0][1])

    def test_mention_is_stripped_before_routing(self):
        service = self.make_service(config=make_config(FEISHU_ROUTE_RULES="后端=BackendDev"))
        payload = message_event(
            text="@_user_1 后端 查一下告警",
            mentions=[{"key": "@_user_1", "name": "小飞", "id": {"open_id": "ou_bot"}}],
        )
        self.post_event(service, payload)
        job = self.submit.jobs[0][1]
        self.assertEqual(job["text"], "后端 查一下告警")
        self.assertEqual(job["agent"], "BackendDev")


class ProcessMessageTest(ServiceTestCase):
    def test_happy_path_acks_then_reports_issue(self):
        service = self.make_service()
        service.process_message(
            chat_id="oc_chat_one",
            message_id="om_1",
            text="帮我查 RJ-120",
            sender_open_id="ou_user",
            sender_name="alice",
            agent="Mika",
        )

        self.assertEqual(len(self.feishu.replies), 2)
        self.assertEqual(self.feishu.replies[0], ("om_1", "已受理，正在创建任务…"))
        created = self.feishu.replies[1][1]
        self.assertIn("RJ-999", created)
        self.assertIn("https://multica.test/issues/111", created)

        call = self.multica.calls[0]
        self.assertEqual(call["title"], "帮我查 RJ-120")
        self.assertEqual(call["assignee"], "Mika")
        self.assertIn("om_1", call["description"])
        self.assertIn("alice", call["description"])

    def test_issue_failure_reports_error(self):
        service = self.make_service(multica=FakeMultica(fail=MulticaError("multica issue create failed (exit 1): no token")))
        service.process_message(
            chat_id="oc_chat_one",
            message_id="om_2",
            text="随便",
            sender_open_id="ou_user",
            sender_name="",
            agent="Mika",
        )
        self.assertEqual(len(self.feishu.replies), 2)
        self.assertIn("创建任务失败", self.feishu.replies[1][1])
        self.assertIn("no token", self.feishu.replies[1][1])

    def test_ack_failure_does_not_block_issue_creation(self):
        class AckBrokenFeishu(FakeFeishu):
            def __init__(self):
                super().__init__()
                self.failures_left = 1

            def reply_to_message(self, message_id, text):
                if self.failures_left:
                    self.failures_left -= 1
                    raise FeishuError("feishu send failed: rate limited", code=99991400)
                return super().reply_to_message(message_id, text)

        feishu = AckBrokenFeishu()
        service = self.make_service(feishu=feishu)
        service.process_message(
            chat_id="oc_chat_one",
            message_id="om_3",
            text="查一下",
            sender_open_id="ou_user",
            sender_name="",
            agent="Mika",
        )
        self.assertEqual(len(self.multica.calls), 1)
        self.assertEqual(len(feishu.replies), 1)
        self.assertIn("RJ-999", feishu.replies[0][1])

    def test_scheduled_job_runs_through_submit(self):
        service = self.make_service()
        self.post_event(service, message_event(text="每日汇总"))
        self.submit.run_all()
        self.assertEqual(len(self.multica.calls), 1)
        self.assertEqual(self.multica.calls[0]["title"], "每日汇总")


class NotifyTest(ServiceTestCase):
    def notify(self, service, body, token="notify-token"):
        headers = f"Bearer {token}" if token is not None else ""
        return service.handle_notify(headers, json.dumps(body, ensure_ascii=False).encode("utf-8"))

    def test_requires_bearer_token(self):
        service = self.make_service()
        self.assertEqual(self.notify(service, {"text": "hi"}, token=None).status, 401)
        self.assertEqual(self.notify(service, {"text": "hi"}, token="wrong").status, 401)
        self.assertEqual(self.feishu.sent, [])

    def test_text_is_required(self):
        service = self.make_service()
        result = self.notify(service, {"text": "   "})
        self.assertEqual(result.status, 400)
        self.assertEqual(result.body["error"]["code"], "text_required")

    def test_unknown_chat_is_refused(self):
        service = self.make_service()
        result = self.notify(service, {"text": "hi", "chat_id": "oc_elsewhere"})
        self.assertEqual(result.status, 403)

    def test_sends_to_default_chat_with_link(self):
        service = self.make_service()
        result = self.notify(service, {"text": "日报", "link": "https://multica.test/issues/1"})
        self.assertEqual(result.status, 200)
        self.assertTrue(result.body["ok"])
        self.assertTrue(result.body["message_id"])
        chat_id, text = self.feishu.sent[0]
        self.assertEqual(chat_id, "oc_chat_one")
        self.assertIn("https://multica.test/issues/1", text)

    def test_link_already_in_text_is_not_duplicated(self):
        service = self.make_service()
        url = "https://multica.test/issues/1"
        self.notify(service, {"text": f"日报 {url}", "link": url})
        self.assertEqual(self.feishu.sent[0][1].count(url), 1)

    def test_feishu_failure_is_502_with_code(self):
        service = self.make_service(
            feishu=FakeFeishu(fail_send=FeishuError("feishu send failed: no permission", code=99991663))
        )
        result = self.notify(service, {"text": "日报"})
        self.assertEqual(result.status, 502)
        self.assertEqual(result.body["error"]["feishu_code"], 99991663)

    def test_malformed_json_is_400(self):
        service = self.make_service()
        self.assertEqual(service.handle_notify("Bearer notify-token", b"{oops").status, 400)


class HealthTest(ServiceTestCase):
    def test_health(self):
        service = self.make_service()
        result = service.health()
        self.assertEqual(result.status, 200)
        self.assertTrue(result.body["ok"])


class ReplyStateMachineTest(ServiceTestCase):
    ISSUE_ID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.post_event(self.service, message_event())
        self.submit.run_all()

    def pending(self, token="notify-token"):
        auth = f"Bearer {token}" if token else ""
        return self.service.handle_pending_results(auth)

    def reply(self, body, token="notify-token"):
        auth = f"Bearer {token}" if token else ""
        return self.service.handle_reply(auth, json.dumps(body, ensure_ascii=False).encode("utf-8"))

    def test_pending_results_requires_bearer_token(self):
        self.assertEqual(self.pending(token=None).status, 401)
        self.assertEqual(self.pending(token="wrong").status, 401)

    def test_pending_results_lists_bound_unrelayed_rows(self):
        # The fallback poller is off by default; pending rows must still be
        # listable and consumable by the push-mode notifier.
        self.assertFalse(self.config.result_poll_enabled)
        result = self.pending()
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["count"], 1)
        item = result.body["results"][0]
        self.assertEqual(item["message_id"], "om_in_1")
        self.assertEqual(item["issue_id"], self.ISSUE_ID)
        self.assertEqual(item["identifier"], "RJ-999")
        self.assertEqual(item["state"], "pending")

    def test_reply_marks_the_row_relayed_and_is_idempotent(self):
        first = self.reply({"issue_id": self.ISSUE_ID, "text": "结论：已完成"})
        self.assertEqual(first.status, 200)
        self.assertTrue(first.body["delivered"])
        self.assertIn(("om_in_1", "结论：已完成"), self.feishu.replies)
        self.assertEqual(self.pending().body["count"], 0)

        before = len(self.feishu.replies)
        second = self.reply({"issue_id": self.ISSUE_ID, "text": "结论：已完成"})
        self.assertEqual(second.status, 200)
        self.assertFalse(second.body["delivered"])
        self.assertEqual(second.body["state"], "relayed")
        self.assertEqual(len(self.feishu.replies), before, "a retry must not post twice")

    def test_a_claim_held_by_another_consumer_returns_409(self):
        self.assertTrue(self.store.claim_result("om_in_1", owner="poller"))
        result = self.reply({"issue_id": self.ISSUE_ID, "text": "结论"})
        self.assertEqual(result.status, 409)
        self.assertEqual(result.body["error"]["code"], "result_claimed")

    def test_concurrent_replies_post_exactly_once(self):
        import threading

        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def attempt() -> None:
            barrier.wait(timeout=5)
            outcome = self.reply({"issue_id": self.ISSUE_ID, "text": "唯一结论"})
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        posted = [r for r in self.feishu.replies if r[1] == "唯一结论"]
        self.assertEqual(len(posted), 1, "the message must be posted exactly once")
        delivered = [r for r in results if r.body.get("delivered") is True]
        self.assertEqual(len(delivered), 1, "exactly one consumer wins the claim")
        # The loser either sees the live claim (409) or the already-relayed
        # row (200 idempotent); neither may post.
        for outcome in results:
            if outcome.body.get("delivered") is True:
                continue
            self.assertIn(outcome.status, (200, 409))
            self.assertFalse(outcome.body.get("delivered"))

    def test_an_enqueue_failure_is_503_and_releases_the_claim(self):
        class FailingReplier:
            def reply(self, message_id, text):
                raise RuntimeError("sqlite is locked")

        service = self.make_service(replier=FailingReplier())
        self.store.claim_message("om_x", chat_id="oc_chat_one", text="x", agent="Mika")
        self.store.bind_issue("om_x", "issue-x", "RJ-X")
        auth = "Bearer notify-token"
        result = service.handle_reply(
            auth, json.dumps({"issue_id": "issue-x", "text": "结论"}).encode("utf-8")
        )
        self.assertEqual(result.status, 503)
        self.assertEqual(result.body["error"]["code"], "reply_enqueue_failed")
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_x"])

    def test_poller_claim_blocks_the_notifier_until_the_result_is_relayed(self):
        import threading

        from bridge.poller import IssueStatusPoller

        # The fallback poller can be enabled explicitly; when it is, it shares
        # this exact claim and still cannot double-post with the notifier.
        self.assertTrue(make_config(FEISHU_RESULT_POLL_ENABLED="true").result_poll_enabled)
        self.assertFalse(self.config.result_poll_enabled)

        self.multica.issues[self.ISSUE_ID] = IssueStatus(
            id=self.ISSUE_ID, identifier="RJ-999", status="done", url=""
        )
        claimed = threading.Event()
        release = threading.Event()
        original = self.multica.get_issue

        def blocking_get(issue_id):
            claimed.set()
            release.wait(timeout=5)
            return original(issue_id)

        self.multica.get_issue = blocking_get
        poller = IssueStatusPoller(self.store, self.multica, self.service.processor)
        worker = threading.Thread(target=poller.tick)
        worker.start()
        self.assertTrue(claimed.wait(timeout=5), "the poller never claimed the row")

        # The poller owns the claim while it works: the notifier must not post.
        blocked = self.reply({"issue_id": self.ISSUE_ID, "text": "notifier 结论"})
        self.assertEqual(blocked.status, 409)

        release.set()
        worker.join(timeout=5)
        # While the poller held the claim the notifier posted nothing; the
        # poller then announced the status without closing the result.
        self.assertEqual([r for r in self.feishu.replies if r[1] == "notifier 结论"], [])
        self.assertEqual(self.store.get_message("om_in_1").result_relayed, 0)
        self.assertEqual([row.message_id for row in self.store.pending_results()], ["om_in_1"])

        # The notifier can now deliver the real conclusion: a status
        # announcement (in_review/done) is not the terminal result.
        retry = self.reply({"issue_id": self.ISSUE_ID, "text": "notifier 结论"})
        self.assertEqual(retry.status, 200)
        self.assertTrue(retry.body["delivered"])
        self.assertEqual([r[1] for r in self.feishu.replies].count("notifier 结论"), 1)

    def test_poller_in_review_does_not_block_the_final_conclusion(self):
        from bridge.poller import IssueStatusPoller

        self.multica.issues[self.ISSUE_ID] = IssueStatus(
            id=self.ISSUE_ID, identifier="RJ-999", status="in_review", url=""
        )
        poller = IssueStatusPoller(self.store, self.multica, self.service.processor)
        self.assertEqual(poller.tick(), 1)
        self.assertEqual(
            len([r[1] for r in self.feishu.replies if "已移交评审" in r[1]]), 1
        )

        record = self.store.get_message("om_in_1")
        self.assertEqual(record.result_relayed, 0)
        self.assertEqual(record.result_state, "pending")
        self.assertEqual(record.status_relayed_status, "in_review")

        # Push mode still owns the conclusion: /internal/reply must deliver it.
        result = self.reply({"issue_id": self.ISSUE_ID, "text": "最终结论"})
        self.assertEqual(result.status, 200)
        self.assertTrue(result.body["delivered"])
        self.assertIn(("om_in_1", "最终结论"), self.feishu.replies)
        self.assertTrue(self.store.get_message("om_in_1").result_relayed)
        self.assertEqual([row.message_id for row in self.store.pending_results()], [])
        self.assertEqual(poller.tick(), 0)

    def test_unknown_issue_is_404(self):
        result = self.reply({"issue_id": "missing", "text": "结论"})
        self.assertEqual(result.status, 404)


if __name__ == "__main__":
    unittest.main()
