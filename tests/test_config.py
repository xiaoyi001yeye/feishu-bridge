import unittest

from bridge.config import Config, ConfigError, redact
from tests.support import BASE_ENV


class ConfigTest(unittest.TestCase):
    def test_missing_required_keys_are_named(self):
        env = dict(BASE_ENV)
        del env["FEISHU_APP_SECRET"]
        del env["FEISHU_NOTIFY_TOKEN"]
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(env)
        self.assertIn("FEISHU_APP_SECRET", str(ctx.exception))
        self.assertIn("FEISHU_NOTIFY_TOKEN", str(ctx.exception))

    def test_empty_chat_whitelist_fails_closed(self):
        env = dict(BASE_ENV)
        env["FEISHU_ALLOWED_CHAT_IDS"] = " , "
        with self.assertRaises(ConfigError):
            Config.from_env(env)

    def test_defaults(self):
        config = Config.from_env(BASE_ENV)
        self.assertEqual(config.default_agent, "Mika")
        self.assertEqual(config.feishu_api_base, "https://open.feishu.cn")
        self.assertEqual(config.dedupe_ttl_seconds, 86400)
        self.assertEqual(config.listen_port, 8080)
        self.assertEqual(config.allowed_chat_ids, frozenset({"oc_chat_one", "oc_chat_two"}))

    def test_route_rules_are_ordered(self):
        config = Config.from_env({**BASE_ENV, "FEISHU_ROUTE_RULES": "后端=BackendDev, 前端 = FrontendDev ,"})
        self.assertEqual(config.route_rules, (("后端", "BackendDev"), ("前端", "FrontendDev")))

    def test_route_rules_reject_bad_shape(self):
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_ROUTE_RULES": "BackendDev"})
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_ROUTE_RULES": "=BackendDev"})

    def test_bad_int_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "DEDUPE_TTL_SECONDS": "a-day"})

    def test_api_base_trailing_slash_trimmed(self):
        config = Config.from_env({**BASE_ENV, "FEISHU_API_BASE": "https://open.feishu.cn/"})
        self.assertEqual(config.feishu_api_base, "https://open.feishu.cn")

    def test_redact_never_leaks(self):
        self.assertEqual(redact(""), "<unset>")
        self.assertNotIn("secret", redact("secret-value-1234"))

    def test_redact_hides_a_secret_entirely_by_default(self):
        # No prefix, no length: `keep=0` must reveal nothing at all.
        self.assertEqual(redact("super-secret-value"), "***")
        self.assertEqual(redact("abcd"), "***")
        self.assertNotIn("u", redact("super-secret-value"))

    def test_redact_can_keep_a_prefix_for_non_secret_identifiers(self):
        self.assertEqual(redact("cli_a1b2c3d4e5f6", keep=4), "cli_" + "*" * 12)

    def test_long_connection_staleness_window(self):
        config = Config.from_env(BASE_ENV)
        self.assertEqual(config.ws_stale_after_seconds, 300.0)
        shorter = Config.from_env({**BASE_ENV, "WS_STALE_AFTER_SECONDS": "45"})
        self.assertEqual(shorter.ws_stale_after_seconds, 45.0)

    def test_default_transport_is_long_connection(self):
        config = Config.from_env(BASE_ENV)
        self.assertEqual(config.inbound_transport, "ws")
        self.assertEqual(config.require_bot_mention, True)
        self.assertEqual(config.ws_backoff_max_seconds, 30.0)
        self.assertFalse(config.result_poll_enabled)

    def test_ws_transport_does_not_need_verify_token(self):
        env = dict(BASE_ENV)
        del env["FEISHU_VERIFY_TOKEN"]
        config = Config.from_env(env)
        self.assertEqual(config.feishu_verify_token, "")

    def test_http_transport_requires_verify_token(self):
        env = dict(BASE_ENV)
        del env["FEISHU_VERIFY_TOKEN"]
        env["FEISHU_INBOUND_TRANSPORT"] = "http"
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(env)
        self.assertIn("FEISHU_VERIFY_TOKEN", str(ctx.exception))

    def test_unknown_transport_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_INBOUND_TRANSPORT": "carrier-pigeon"})

    def test_bot_open_id_is_required_to_verify_the_mention(self):
        env = dict(BASE_ENV)
        env["FEISHU_BOT_OPEN_ID"] = ""
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(env)
        self.assertIn("FEISHU_BOT_OPEN_ID", str(ctx.exception))

    def test_default_agent_is_required_not_hardcoded(self):
        env = dict(BASE_ENV)
        env["FEISHU_DEFAULT_AGENT"] = ""
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(env)
        self.assertIn("FEISHU_DEFAULT_AGENT", str(ctx.exception))

    def test_bad_bool_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_REQUIRE_BOT_MENTION": "maybe"})

    def test_bad_message_link_template_fails_startup(self):
        # A template that can never render used to fail every accepted
        # message *after* the user had already been acknowledged.
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({**BASE_ENV, "FEISHU_MESSAGE_LINK_TEMPLATE": "https://x/{message_id"})
        self.assertIn("FEISHU_MESSAGE_LINK_TEMPLATE", str(ctx.exception))
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_MESSAGE_LINK_TEMPLATE": "https://x/{wrong}"})
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "FEISHU_MESSAGE_LINK_TEMPLATE": "https://x/no-placeholder"})

    def test_bad_issue_url_template_fails_startup(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({**BASE_ENV, "MULTICA_ISSUE_URL_TEMPLATE": "https://x/{identifier"})
        self.assertIn("MULTICA_ISSUE_URL_TEMPLATE", str(ctx.exception))
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "MULTICA_ISSUE_URL_TEMPLATE": "https://x/{nope}"})
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE_ENV, "MULTICA_ISSUE_URL_TEMPLATE": "https://x/static"})

    def test_good_templates_still_pass(self):
        config = Config.from_env(
            {
                **BASE_ENV,
                "FEISHU_MESSAGE_LINK_TEMPLATE": "https://m.test/{message_id}",
                "MULTICA_ISSUE_URL_TEMPLATE": "https://multica.test/{identifier}",
            }
        )
        self.assertIn("{message_id}", config.message_link_template)

    def test_result_poll_defaults_off_and_claim_timeout(self):
        config = Config.from_env(BASE_ENV)
        self.assertFalse(config.result_poll_enabled)
        self.assertEqual(config.result_claim_timeout_seconds, 600.0)
        enabled = Config.from_env({
            **BASE_ENV,
            "FEISHU_RESULT_POLL_ENABLED": "true",
            "FEISHU_RESULT_CLAIM_TIMEOUT_SECONDS": "120",
        })
        self.assertTrue(enabled.result_poll_enabled)
        self.assertEqual(enabled.result_claim_timeout_seconds, 120.0)


if __name__ == "__main__":
    unittest.main()
