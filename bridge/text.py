"""Feishu message text helpers.

Feishu replaces every @mention in ``text`` with a ``@_user_<n>``
placeholder; the human-readable name only exists in
``event.message.mentions``. Rich-text (``post``) messages carry a nested
element structure instead of a plain string. The bridge normalises both
shapes to plain text, drops the bot's own mention, and derives the issue
title from the first meaningful line.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

_PLACEHOLDER = re.compile(r"@_user_\d+")
_LEFTOVER_PLACEHOLDER = re.compile(r"@_user_\w*")
_MAX_TITLE = 60

_EMPTY_TEXT = "飞书群消息创建的任务"


def _decode_content(content: Any) -> Mapping[str, Any] | None:
    if isinstance(content, Mapping):
        return content
    if isinstance(content, str):
        try:
            decoded = json.loads(content)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, Mapping) else None
    return None


def message_text(message: Mapping[str, Any]) -> str:
    """Return the plain text of a ``text`` message, or ''."""
    decoded = _decode_content(message.get("content"))
    if decoded is None:
        return ""
    text = decoded.get("text")
    return text.strip() if isinstance(text, str) else ""


def _post_body(decoded: Mapping[str, Any]) -> Mapping[str, Any]:
    """Unwrap the localised post envelope (``{"zh_cn": {...}}``) when present."""
    if "content" in decoded:
        return decoded
    for locale in ("zh_cn", "en_us", "ja_jp"):
        candidate = decoded.get(locale)
        if isinstance(candidate, Mapping):
            return candidate
    return decoded


def _post_element_text(element: Mapping[str, Any], bot_open_id: str) -> str:
    tag = element.get("tag")
    if tag == "text":
        return str(element.get("text") or "")
    if tag in ("a", "link"):
        return str(element.get("text") or element.get("href") or "")
    if tag == "at":
        user_id = str(element.get("user_id") or "")
        if bot_open_id and user_id == bot_open_id:
            return ""
        if user_id.startswith("@_user_"):
            return user_id  # resolved later through the mentions table
        name = element.get("user_name") or user_id
        return f"@{name}" if name else ""
    if tag == "img":
        return "[图片]"
    if tag == "media":
        return "[视频]"
    if tag == "emotion":
        return str(element.get("text") or "")
    if tag in ("code_block", "md"):
        return str(element.get("text") or "")
    if tag == "hr":
        return ""
    return str(element.get("text") or "")


def post_text(message: Mapping[str, Any], bot_open_id: str = "") -> str:
    """Flatten a ``post`` (rich text) message to plain text, row per line."""
    decoded = _decode_content(message.get("content"))
    if decoded is None:
        return ""
    body = _post_body(decoded)
    lines: list[str] = []
    title = body.get("title")
    if isinstance(title, str) and title.strip():
        lines.append(title.strip())
    rows = body.get("content")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            parts = [
                _post_element_text(element, bot_open_id)
                for element in row
                if isinstance(element, Mapping)
            ]
            lines.append("".join(parts))
    return "\n".join(line.strip() for line in lines if line and line.strip())


def extract_text(message: Mapping[str, Any], mentions: Iterable[Mapping[str, Any]] = (), bot_open_id: str = "") -> str:
    """Plain text for ``text`` and ``post`` messages; '' for anything else.

    Every ``@_user_N`` placeholder is replaced by the mentioned name, except
    the bot's own mention which is removed entirely. Unknown placeholders are
    dropped so no raw placeholder ever reaches an issue title.
    """
    message_type = message.get("message_type")
    if message_type == "text":
        raw = message_text(message)
    elif message_type == "post":
        raw = post_text(message, bot_open_id)
    else:
        return ""
    return render_text(raw, mentions, bot_open_id)


def render_text(text: str, mentions: Iterable[Mapping[str, Any]] = (), bot_open_id: str = "") -> str:
    """Replace placeholders with @name and drop the bot's own mention."""
    by_placeholder: dict[str, str] = {}
    for mention in mentions or ():
        key = mention.get("key")
        name = mention.get("name")
        mention_id = mention.get("id")
        open_id = mention_id.get("open_id") if isinstance(mention_id, Mapping) else None
        if not isinstance(key, str) or not key:
            continue
        if bot_open_id and open_id == bot_open_id:
            by_placeholder[key] = ""
            continue
        by_placeholder[key] = f"@{name}" if isinstance(name, str) and name else ""

    def _replace(match: re.Match[str]) -> str:
        return by_placeholder.get(match.group(0), "")

    rendered = _PLACEHOLDER.sub(_replace, text)
    rendered = _LEFTOVER_PLACEHOLDER.sub("", rendered)
    rendered = re.sub(r"[ \t]{2,}", " ", rendered)
    return "\n".join(line.strip() for line in rendered.splitlines()).strip()


def title_from(text: str, limit: int = _MAX_TITLE) -> str:
    for line in (text or "").splitlines():
        candidate = line.strip().lstrip("#").strip()
        if candidate:
            if len(candidate) <= limit:
                return candidate
            return candidate[: limit - 1].rstrip() + "…"
    return _EMPTY_TEXT


def build_description(
    *,
    text: str,
    chat_id: str,
    message_id: str,
    sender_name: str,
    sender_open_id: str,
    chat_share_link: str = "",
    message_link: str = "",
) -> str:
    lines = [
        "## 来源",
        "",
        "由飞书群消息自动创建。",
        "",
        "## 原始消息",
        "",
        text or "(空消息)",
        "",
        "## 上下文",
        "",
        f"- 发起人：{sender_name or '未知'}（open_id: {sender_open_id or '未知'}）",
        f"- 群 chat_id：{chat_id}",
        f"- 消息 message_id：{message_id}",
    ]
    if message_link:
        lines.append(f"- 飞书消息链接：{message_link}")
    if chat_share_link:
        lines.append(f"- 群分享链接：{chat_share_link}")
    return "\n".join(lines) + "\n"


def message_link(template: str, message_id: str) -> str:
    if not template or not message_id:
        return ""
    try:
        return template.format(message_id=message_id)
    except (KeyError, IndexError, ValueError):
        return template
