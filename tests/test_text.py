import json
import unittest

from bridge.router import resolve_agent
from bridge.text import (
    build_description,
    extract_text,
    message_link,
    message_text,
    post_text,
    render_text,
    title_from,
)


class MessageTextTest(unittest.TestCase):
    def test_parses_json_string_content(self):
        self.assertEqual(message_text({"content": json.dumps({"text": " hello "})}), "hello")

    def test_parses_mapping_content(self):
        self.assertEqual(message_text({"content": {"text": "hi"}}), "hi")

    def test_bad_content_is_empty(self):
        self.assertEqual(message_text({"content": "not json"}), "")
        self.assertEqual(message_text({}), "")
        self.assertEqual(message_text({"content": {"image_key": "x"}}), "")


class RenderTextTest(unittest.TestCase):
    def test_replaces_mentions_with_names(self):
        text = "@_user_1 @_user_2 帮我看下 RJ-120"
        mentions = [
            {"key": "@_user_1", "name": "小飞", "id": {"open_id": "ou_bot"}},
            {"key": "@_user_2", "name": "alice", "id": {"open_id": "ou_user"}},
        ]
        self.assertEqual(render_text(text, mentions, bot_open_id="ou_bot"), "@alice 帮我看下 RJ-120")

    def test_unknown_placeholder_is_dropped(self):
        self.assertEqual(render_text("@_user_9 你好", [], bot_open_id="ou_bot"), "你好")

    def test_plain_text_untouched(self):
        self.assertEqual(render_text("  纯文本  ", [], bot_open_id=""), "纯文本")


class TitleTest(unittest.TestCase):
    def test_uses_first_non_empty_line(self):
        self.assertEqual(title_from("\n  \n### 帮我查告警\n细节"), "帮我查告警")

    def test_truncates_long_title(self):
        title = title_from("啊" * 100)
        self.assertEqual(len(title), 60)
        self.assertTrue(title.endswith("…"))

    def test_falls_back_when_empty(self):
        self.assertEqual(title_from("   "), "飞书群消息创建的任务")


class DescriptionTest(unittest.TestCase):
    def test_contains_traceability_fields(self):
        description = build_description(
            text="帮我看下 RJ-120",
            chat_id="oc_chat_one",
            message_id="om_1",
            sender_name="alice",
            sender_open_id="ou_user",
            chat_share_link="https://feishu.test/chat",
            message_link="https://applink.feishu.cn/client/message/link/open?message_id=om_1",
        )
        for fragment in ("帮我看下 RJ-120", "oc_chat_one", "om_1", "alice", "ou_user", "https://feishu.test/chat"):
            self.assertIn(fragment, description)
        self.assertIn("飞书消息链接", description)
        self.assertIn("https://applink.feishu.cn/client/message/link/open?message_id=om_1", description)


class PostMessageTest(unittest.TestCase):
    def _post(self, rows, title=""):
        return {"message_type": "post", "content": json.dumps({"title": title, "content": rows}, ensure_ascii=False)}

    def test_rows_become_lines(self):
        message = self._post(
            [
                [{"tag": "text", "text": "第一行"}],
                [{"tag": "text", "text": "第二行"}],
            ]
        )
        self.assertEqual(post_text(message), "第一行\n第二行")

    def test_bot_mention_element_is_dropped(self):
        message = self._post([[{"tag": "at", "user_id": "ou_bot"}, {"tag": "text", "text": " 帮我看下"}]])
        self.assertEqual(post_text(message, bot_open_id="ou_bot").strip(), "帮我看下")

    def test_other_mention_keeps_the_name(self):
        message = self._post([[{"tag": "at", "user_id": "ou_peer", "user_name": "alice"}, {"tag": "text", "text": " 看下"}]])
        self.assertEqual(post_text(message, bot_open_id="ou_bot"), "@alice 看下")

    def test_links_and_images_are_readable(self):
        message = self._post(
            [
                [
                    {"tag": "a", "text": "发布单", "href": "https://example.test/1"},
                    {"tag": "img", "image_key": "img_x"},
                ]
            ]
        )
        self.assertIn("发布单", post_text(message))
        self.assertIn("[图片]", post_text(message))

    def test_localised_post_envelope(self):
        message = {
            "message_type": "post",
            "content": json.dumps({"zh_cn": {"title": "标题", "content": [[{"tag": "text", "text": "正文"}]]}}),
        }
        self.assertEqual(post_text(message), "标题\n正文")

    def test_extract_removes_placeholders_from_post(self):
        message = self._post([[{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 查告警"}]])
        mentions = [{"key": "@_user_1", "name": "小飞", "id": {"open_id": "ou_bot"}}]
        self.assertEqual(extract_text(message, mentions, "ou_bot"), "查告警")

    def test_extract_returns_empty_for_unhandled_types(self):
        self.assertEqual(extract_text({"message_type": "image", "content": "{}"}, [], "ou_bot"), "")


class MessageLinkTest(unittest.TestCase):
    def test_template_is_filled(self):
        self.assertEqual(
            message_link("https://applink.feishu.cn/client/message/link/open?message_id={message_id}", "om_9"),
            "https://applink.feishu.cn/client/message/link/open?message_id=om_9",
        )

    def test_bad_template_is_returned_as_is(self):
        self.assertEqual(message_link("https://x/{other}", "om_9"), "https://x/{other}")


class RouterTest(unittest.TestCase):
    RULES = (("后端", "BackendDev"), ("前端", "FrontendDev"))

    def test_first_match_wins(self):
        self.assertEqual(resolve_agent("前端页面改一下", self.RULES, "Mika"), "FrontendDev")

    def test_default_when_no_match(self):
        self.assertEqual(resolve_agent("随便聊聊", self.RULES, "Mika"), "Mika")

    def test_empty_text_uses_default(self):
        self.assertEqual(resolve_agent("", self.RULES, "Mika"), "Mika")


if __name__ == "__main__":
    unittest.main()
