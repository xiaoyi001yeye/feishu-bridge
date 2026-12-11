"""The Docker HEALTHCHECK must judge the body, not merely a 200.

``/healthz`` returns 200 even while the long connection is reconnecting (the
process is alive), so a probe that only checks the status code would report a
dead inbound link as healthy. The check below runs the exact ``python3 -c``
script from the Dockerfile against a local server.
"""

import json
import os
import re
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def healthcheck_script() -> str:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r'CMD python3 -c "(.*)"\s*$', text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError("Dockerfile has no HEALTHCHECK python3 -c command")
    return match.group(1)


class HealthHandler(BaseHTTPRequestHandler):
    payload: dict = {}

    def log_message(self, *args):  # silence
        pass

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class DockerHealthcheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/healthz"
        cls.script = healthcheck_script()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def check(self, payload: dict) -> int:
        HealthHandler.payload = payload
        env = dict(os.environ)
        env["BRIDGE_HEALTH_URL"] = self.url
        completed = subprocess.run(
            [sys.executable, "-c", self.script],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return completed.returncode

    def test_a_healthy_long_connection_passes(self):
        self.assertEqual(self.check({"ok": True, "long_connection": {"healthy": True}}), 0)

    def test_a_reconnecting_long_connection_fails_even_with_http_200(self):
        self.assertNotEqual(self.check({"ok": True, "long_connection": {"healthy": False}}), 0)

    def test_a_not_ok_body_fails(self):
        self.assertNotEqual(self.check({"ok": False, "long_connection": {"healthy": True}}), 0)

    def test_http_transport_without_long_connection_passes_on_ok(self):
        self.assertEqual(self.check({"ok": True}), 0)


if __name__ == "__main__":
    unittest.main()
