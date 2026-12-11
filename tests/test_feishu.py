import json
import unittest

from bridge.feishu import RATE_LIMIT_CODES, FeishuClient, FeishuError


class FeishuClientTest(unittest.TestCase):
    def make_client(self, responses):
        """responses: list of (path, payload) returned by the fake transport."""
        client = FeishuClient(
            "cli_app",
            "secret",
            api_base="https://open.feishu.cn",
            sleep=lambda seconds: self.sleeps.append(seconds),
        )
        self.sleeps = []
        self.calls = []

        def fake_request(method, path, body, token):
            self.calls.append((method, path, body, token))
            for candidate_path, payload in responses:
                if candidate_path in path:
                    if isinstance(payload, list):
                        return payload.pop(0)
                    return payload
            raise AssertionError(f"unexpected path {path}")

        client._request = fake_request  # type: ignore[assignment]
        return client

    TOKEN_OK = {"code": 0, "tenant_access_token": "t-abc", "expire": 7200}

    def test_send_uses_chat_id_and_returns_message_id(self):
        client = self.make_client(
            [
                ("tenant_access_token", self.TOKEN_OK),
                ("/open-apis/im/v1/messages", {"code": 0, "data": {"message_id": "om_1"}}),
            ]
        )
        result = client.send_to_chat("oc_1", "hello")
        self.assertEqual(result.message_id, "om_1")
        send_call = self.calls[-1]
        self.assertIn("receive_id_type=chat_id", send_call[1])
        self.assertEqual(send_call[2]["receive_id"], "oc_1")
        self.assertEqual(json.loads(send_call[2]["content"]), {"text": "hello"})
        self.assertEqual(send_call[3], "t-abc")

    def test_token_is_cached(self):
        client = self.make_client(
            [
                ("tenant_access_token", self.TOKEN_OK),
                ("/open-apis/im/v1/messages", {"code": 0, "data": {"message_id": "om_1"}}),
            ]
        )
        client.send_to_chat("oc_1", "a")
        client.send_to_chat("oc_1", "b")
        token_calls = [call for call in self.calls if "tenant_access_token" in call[1]]
        self.assertEqual(len(token_calls), 1)

    def test_rate_limit_is_retried(self):
        client = self.make_client(
            [
                ("tenant_access_token", self.TOKEN_OK),
                (
                    "/open-apis/im/v1/messages",
                    [
                        {"code": 99991400, "msg": "too many requests"},
                        {"code": 0, "data": {"message_id": "om_2"}},
                    ],
                ),
            ]
        )
        result = client.send_to_chat("oc_1", "hello")
        self.assertEqual(result.message_id, "om_2")
        self.assertEqual(len(self.sleeps), 1)
        self.assertIn(99991400, RATE_LIMIT_CODES)

    def test_permission_error_is_not_retried(self):
        client = self.make_client(
            [
                ("tenant_access_token", self.TOKEN_OK),
                ("/open-apis/im/v1/messages", {"code": 99991663, "msg": "no permission"}),
            ]
        )
        with self.assertRaises(FeishuError) as ctx:
            client.send_to_chat("oc_1", "hello")
        self.assertTrue(ctx.exception.permission_related)
        self.assertEqual(self.sleeps, [])

    def test_missing_message_id_is_an_error_not_a_success(self):
        client = self.make_client(
            [("tenant_access_token", self.TOKEN_OK), ("/open-apis/im/v1/messages", {"code": 0, "data": {}})]
        )
        with self.assertRaises(FeishuError):
            client.send_to_chat("oc_1", "hello")

    def test_bad_credentials_are_reported(self):
        client = self.make_client(
            [("tenant_access_token", {"code": 10003, "msg": "invalid app_id or app_secret"})]
        )
        with self.assertRaises(FeishuError) as ctx:
            client.send_to_chat("oc_1", "hello")
        self.assertIn("tenant_access_token", str(ctx.exception))

    def test_reply_quotes_message_id(self):
        client = self.make_client(
            [
                ("tenant_access_token", self.TOKEN_OK),
                ("/open-apis/im/v1/messages", {"code": 0, "data": {"message_id": "om_3"}}),
            ]
        )
        client.reply_to_message("om/in 1", "ack")
        self.assertIn("/reply", self.calls[-1][1])
        self.assertIn("om%2Fin%201", self.calls[-1][1])


if __name__ == "__main__":
    unittest.main()
