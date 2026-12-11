"""Shared fixtures for the test suite (no network, no real CLI)."""

from __future__ import annotations

import json
from typing import Any

from bridge.config import Config
from bridge.feishu import SendResult
from bridge.multica import CreatedIssue, IssueStatus
from bridge.store import BridgeStore

BASE_ENV = {
    "FEISHU_APP_ID": "cli_test_app",
    "FEISHU_APP_SECRET": "test-secret",
    "FEISHU_VERIFY_TOKEN": "verify-token",
    "FEISHU_NOTIFY_TOKEN": "notify-token",
    "FEISHU_ALLOWED_CHAT_IDS": "oc_chat_one,oc_chat_two",
    "FEISHU_BOT_OPEN_ID": "ou_bot",
    "FEISHU_DEFAULT_AGENT": "Mika",
    "FEISHU_ENCRYPT_KEY": "",
    "DEDUPE_DB_PATH": ":memory:",
    "MULTICA_ISSUE_URL_TEMPLATE": "https://multica.test/issues/{id}",
}


def make_config(**overrides: str) -> Config:
    env = dict(BASE_ENV)
    env.update(overrides)
    return Config.from_env(env)


class FakeFeishu:
    def __init__(self, fail_send: Exception | None = None) -> None:
        self.replies: list[tuple[str, str]] = []
        self.sent: list[tuple[str, str]] = []
        self.fail_send = fail_send
        self.reply_failures = 0
        self._next = 0

    def _new_id(self) -> str:
        self._next += 1
        return f"om_{self._next}"

    def reply_to_message(self, message_id: str, text: str) -> SendResult:
        if self.reply_failures > 0:
            self.reply_failures -= 1
            from bridge.feishu import FeishuError

            raise FeishuError("feishu send failed: rate limited", code=99991400)
        self.replies.append((message_id, text))
        return SendResult(self._new_id())

    def send_to_chat(self, chat_id: str, text: str) -> SendResult:
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append((chat_id, text))
        return SendResult(self._new_id())


class FakeMultica:
    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.issues: dict[str, IssueStatus] = {}
        self.conclusions: dict[str, str] = {}

    def create_issue(self, title: str, description: str, assignee: str | None = None, **kwargs: Any) -> CreatedIssue:
        self.calls.append({"title": title, "description": description, "assignee": assignee})
        if self.fail is not None:
            raise self.fail
        return CreatedIssue(id="11111111-2222-3333-4444-555555555555", identifier="RJ-999", url="https://multica.test/issues/111")

    def get_issue(self, issue_id: str) -> IssueStatus:
        return self.issues.get(
            issue_id,
            IssueStatus(id=issue_id, identifier="RJ-999", status="in_progress", url="https://multica.test/issues/111"),
        )


class FakeStore(BridgeStore):
    """Real SQLite store on ``:memory:`` -- persistence semantics matter here."""

    def __init__(self) -> None:
        super().__init__(":memory:")


class RecordingSubmit:
    """Collects scheduled jobs instead of running them."""

    def __init__(self) -> None:
        self.jobs: list[tuple[Any, dict[str, Any]]] = []

    def __call__(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((fn, kwargs))

    def run_all(self) -> None:
        for fn, kwargs in self.jobs:
            fn(**kwargs)


def mentions_for(bot: bool = True) -> list[dict[str, Any]]:
    return [
        {
            "key": "@_user_1",
            "name": "小飞" if bot else "alice",
            "mentioned_type": "bot" if bot else "user",
            "id": {"open_id": "ou_bot" if bot else "ou_other"},
        }
    ]


def message_event(
    *,
    text: str = "@_user_1 帮我看下 RJ-120 的进展",
    chat_id: str = "oc_chat_one",
    message_id: str = "om_in_1",
    open_id: str = "ou_user",
    message_type: str = "text",
    event_id: str = "ev_1",
    mentions: list[dict[str, Any]] | None = None,
    token: str = "verify-token",
    chat_type: str = "group",
    content: Any = None,
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "token": token,
            "create_time": "1700000000000",
        },
        "event": {
            "sender": {"sender_id": {"open_id": open_id}, "sender_type": "user"},
            "message": {
                "chat_id": chat_id,
                "message_id": message_id,
                "chat_type": chat_type,
                "message_type": message_type,
                "content": content if content is not None else json.dumps({"text": text}, ensure_ascii=False),
                "mentions": mentions_for(True) if mentions is None else mentions,
            },
        },
    }
