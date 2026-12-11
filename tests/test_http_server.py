import http.client
import json
import threading
import unittest

from bridge.http_server import make_server
from bridge.service import FeishuBridgeService
from tests.support import FakeFeishu, FakeMultica, FakeStore, RecordingSubmit, make_config


class HttpServerTest(unittest.TestCase):
    def setUp(self):
        # The legacy callback endpoint is only routed when it is enabled.
        self.config = make_config(FEISHU_INBOUND_TRANSPORT="both")
        self.feishu = FakeFeishu()
        self.service = FeishuBridgeService(
            self.config,
            feishu=self.feishu,
            multica=FakeMultica(),
            store=FakeStore(),
            submit=RecordingSubmit(),
        )
        self.server = make_server("127.0.0.1", 0, self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.service.close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
        finally:
            connection.close()

    def test_health(self):
        status, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_unknown_path_is_404(self):
        self.assertEqual(self.request("GET", "/nope")[0], 404)
        self.assertEqual(self.request("POST", "/nope", body=b"{}")[0], 404)

    def test_url_verification_over_http(self):
        payload = json.dumps({"type": "url_verification", "challenge": "xyz", "token": "verify-token"}).encode()
        status, body = self.request(
            "POST", "/feishu/event", body=payload, headers={"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["challenge"], "xyz")

    def test_notify_over_http(self):
        payload = json.dumps({"text": "构建完成"}).encode()
        status, body = self.request(
            "POST",
            "/internal/notify",
            body=payload,
            headers={"Content-Type": "application/json", "Authorization": "Bearer notify-token"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["message_id"])
        self.assertEqual(self.feishu.sent, [("oc_chat_one", "构建完成")])

    def test_notify_without_auth_is_401(self):
        status, body = self.request("POST", "/internal/notify", body=b'{"text":"x"}')
        self.assertEqual(status, 401)
        self.assertFalse(body["ok"])

    def test_missing_content_length_is_411(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/internal/notify")
        connection.putheader("Authorization", "Bearer notify-token")
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 411)
        response.read()

    def test_declared_oversized_body_is_413(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/feishu/event")
        connection.putheader("Content-Length", str(2 * 1024 * 1024))
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 413)
        response.read()


if __name__ == "__main__":
    unittest.main()
