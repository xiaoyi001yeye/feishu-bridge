"""The startup banner must never leak a secret, not even a prefix.

``/var/log/feishu-bridge/bridge.log`` is readable by the service account and
by anyone with ``journalctl`` access, and it is shipped to log collectors, so
a partial App Secret in it is a leaked App Secret: a 4-character prefix
narrows a brute-force search enormously.
"""

import unittest

from bridge.__main__ import log_startup
from tests.support import make_config

SECRET = "Secr3t-Value-That-Must-Never-Appear"
NOTIFY_TOKEN = "notify-token-value-must-not-leak"


class StartupLogTest(unittest.TestCase):
    def setUp(self):
        self.config = make_config(
            FEISHU_APP_SECRET=SECRET,
            FEISHU_NOTIFY_TOKEN=NOTIFY_TOKEN,
        )

    def _capture(self) -> str:
        with self.assertLogs("feishu-bridge", level="INFO") as captured:
            log_startup(self.config)
        return "\n".join(captured.output)

    def test_secret_is_replaced_by_a_fixed_placeholder(self):
        text = self._capture()
        self.assertIn("secret=***", text)
        self.assertNotIn(SECRET, text)

    def test_no_prefix_of_the_secret_appears(self):
        text = self._capture()
        # A 1-3 character prefix is meaningless (it collides with ordinary
        # words), but from 4 characters up a prefix is a real leak.
        for length in range(4, len(SECRET) + 1):
            self.assertNotIn(SECRET[:length], text, f"secret prefix of length {length} leaked")

    def test_secret_length_is_not_disclosed(self):
        text = self._capture()
        self.assertNotIn("*" * len(SECRET), text)

    def test_notify_token_never_appears(self):
        self.assertNotIn(NOTIFY_TOKEN, self._capture())

    def test_app_id_prefix_is_kept_for_correlation(self):
        # The app_id is an identifier, not a credential: a short prefix is
        # deliberate so log lines can be matched to an app.
        self.assertIn("cli_", self._capture())


if __name__ == "__main__":
    unittest.main()
