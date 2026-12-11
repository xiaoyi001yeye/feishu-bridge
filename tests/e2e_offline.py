#!/usr/bin/env python3
"""Offline end-to-end run: real bridge code, fake Feishu, fake multica CLI.

Nothing touches the network or the real platform:

* a real ``http.server`` impersonates the Feishu open platform (token, reply,
  send) on 127.0.0.1;
* a shell script impersonates ``$MULTICA_CLI_PATH`` and records every argv,
  including the ``--description-file`` contents;
* real ``lark-oapi`` ``P2ImMessageReceiveV1`` objects are pushed through the
  SDK's own dispatcher, i.e. the same code path a WebSocket frame takes.

Usage:
    PYTHONPATH=.:<pylibs> python3 tests/e2e_offline.py

Exit code 0 means every assertion below held.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bridge.config import Config
from bridge.core import InboundProcessor
from bridge.feishu import FeishuClient
from bridge.multica import MulticaCliClient
from bridge.replier import OutboxReplier
from bridge.service import FeishuBridgeService
from bridge.store import BridgeStore
from bridge.ws_client import LongConnectionSource

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}")
    if not condition:
        FAILURES.append(label)


# --------------------------------------------------------------------------
# fake Feishu open platform
# --------------------------------------------------------------------------
class FakeFeishu:
    def __init__(self) -> None:
        self.replies: list[dict] = []
        self.sends: list[dict] = []
        self.fail_replies = 0
        self.lock = threading.Lock()

    def handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence
                pass

            def _json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/open-apis/auth/v3/tenant_access_token/internal":
                    self._json(200, {"code": 0, "tenant_access_token": "t-fake", "expire": 7200})
                    return
                if "/reply" in self.path:
                    with outer.lock:
                        if outer.fail_replies > 0:
                            outer.fail_replies -= 1
                            self._json(500, {"code": 500, "msg": "internal error"})
                            return
                        outer.replies.append(
                            {
                                "path": self.path,
                                "text": json.loads(body["content"])["text"],
                            }
                        )
                    self._json(200, {"code": 0, "data": {"message_id": f"om_out_{len(outer.replies)}"}})
                    return
                if self.path.startswith("/open-apis/im/v1/messages"):
                    with outer.lock:
                        outer.sends.append(
                            {"path": self.path, "text": json.loads(body["content"])["text"]}
                        )
                    self._json(200, {"code": 0, "data": {"message_id": f"om_send_{len(outer.sends)}"}})
                    return
                self._json(404, {"code": 404, "msg": "not found"})

        return Handler


# --------------------------------------------------------------------------
# fake multica CLI
# --------------------------------------------------------------------------
FAKE_CLI = """#!/bin/bash
printf '%s\\n' "$*" >> "{log}"
case "$1 $2" in
  "issue create")
    title=""
    desc=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --title) title="$2"; shift 2 ;;
        --description-file) desc="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    printf 'TITLE=%s\\n' "$title" >> "{log}"
    if [ -n "$desc" ]; then cat "$desc" >> "{log}"; fi
    printf -- '---\\n' >> "{log}"
    case "$title" in
      *失败*) echo "simulated CLI failure" >&2; exit 1 ;;
    esac
    n=0
    [ -f "{counter}" ] && n=$(cat "{counter}")
    n=$((n+1))
    echo "$n" > "{counter}"
    id=$(printf '11111111-2222-3333-4444-5555555555%02d' "$n")
    printf '{"id":"%s","identifier":"RJ-1201","url":"https://multica.test/issues/%s"}\n' "$id" "$n"
    ;;
  "issue get")
    echo '{"id":"11111111-2222-3333-4444-555555555555","identifier":"RJ-1201","status":"done","url":"https://multica.test/issues/111"}'
    ;;
  *) echo "unsupported: $*" >&2; exit 1 ;;
esac
"""


# --------------------------------------------------------------------------
# event factory: real SDK objects, exactly what the WS frame decodes to
# --------------------------------------------------------------------------
def sdk_event(message_id: str, text: str, *, mentions_bot: bool = True, message_type: str = "text", content=None):
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

    if content is None:
        content = json.dumps({"text": text}, ensure_ascii=False)
    mentions = (
        [{"key": "@_user_1", "name": "小飞", "mentioned_type": "bot", "id": {"open_id": "ou_bot"}}]
        if mentions_bot
        else []
    )
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {
                "event_id": f"ev_{message_id}",
                "event_type": "im.message.receive_v1",
                "token": "",
                "create_time": "1700000000000",
            },
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender"}, "sender_type": "user"},
                "message": {
                    "message_id": message_id,
                    "chat_id": "oc_example_chat",
                    "chat_type": "group",
                    "message_type": message_type,
                    "content": content,
                    "mentions": mentions,
                },
            },
        }
    )


def wait_jobs(processor: InboundProcessor, timeout: float = 10.0) -> None:
    """Block until every job submitted so far finished (tracked futures)."""
    tracker = getattr(processor, "_e2e_tracker", None)
    if tracker is None:
        raise RuntimeError("call track_jobs(processor) before submitting events")
    for future in list(tracker["futures"]):
        future.result(timeout=timeout)
    tracker["futures"].clear()


def track_jobs(processor: InboundProcessor):
    """Wrap the processor's submit so the harness can join the real worker pool."""
    tracker: dict = {"futures": []}
    executor = processor._executor  # noqa: SLF001 - offline harness
    original = executor.submit

    def submit(fn, *args, **kwargs):
        future = original(fn, *args, **kwargs)
        tracker["futures"].append(future)
        return future

    processor._submit = submit  # noqa: SLF001
    processor._e2e_tracker = tracker  # noqa: SLF001
    return processor


def build(config: Config, store: BridgeStore, replier: OutboxReplier, feishu: FeishuClient):
    multica = MulticaCliClient(cli_path=config.multica_cli_path, url_template=config.multica_issue_url_template)
    service = FeishuBridgeService(config, feishu=feishu, multica=multica, store=store, replier=replier)
    return service, multica


def main() -> int:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s", stream=sys.stdout)
    if not importlib.util.find_spec("lark_oapi"):
        print("lark-oapi is not installed; install requirements.txt first", file=sys.stderr)
        return 2

    workdir = Path(tempfile.mkdtemp(prefix="bridge-e2e-"))
    cli_log = workdir / "cli.log"
    cli_path = workdir / "multica"
    counter = workdir / "cli.counter"
    cli_script = FAKE_CLI.replace("{log}", str(cli_log)).replace("{counter}", str(counter))
    cli_path.write_text(cli_script, encoding="utf-8")
    cli_path.chmod(0o755)
    state_db = workdir / "state.db"

    fake = FakeFeishu()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    api_base = f"http://127.0.0.1:{server.server_address[1]}"

    env = {
        "FEISHU_APP_ID": "cli_fake",
        "FEISHU_APP_SECRET": "secret",
        "FEISHU_NOTIFY_TOKEN": "notify-token",
        "FEISHU_ALLOWED_CHAT_IDS": "oc_example_chat",
        "FEISHU_BOT_OPEN_ID": "ou_bot",
        "FEISHU_DEFAULT_AGENT": "Mika",
        "FEISHU_API_BASE": api_base,
        "FEISHU_INBOUND_TRANSPORT": "ws",
        "DEDUPE_DB_PATH": str(state_db),
        "MULTICA_CLI_PATH": str(cli_path),
        "MULTICA_ISSUE_URL_TEMPLATE": "https://multica.test/issues/{id}",
        "OUTBOX_BASE_DELAY_SECONDS": "0.1",
    }
    config = Config.from_env(env)

    feishu = FeishuClient(app_id=config.feishu_app_id, app_secret=config.feishu_app_secret, api_base=api_base)
    store = BridgeStore(str(state_db))
    replier = OutboxReplier(feishu, store, max_attempts=3, base_delay=0.1)
    service, multica = build(config, store, replier, feishu)
    track_jobs(service.processor)

    # The real WS wrapper builds the real SDK dispatcher; we then push frames
    # through that dispatcher exactly like an inbound WebSocket frame.
    source = LongConnectionSource(
        app_id=config.feishu_app_id,
        app_secret=config.feishu_app_secret,
        handler=service.processor.accept_envelope,
        domain=api_base,
    )
    dispatcher = source.build_event_dispatcher()
    processor_impl = dispatcher._processorMap["p2.im.message.receive_v1"]

    print(f"fake feishu at {api_base}")
    print(f"fake multica at {cli_path}")
    print(f"state db at {state_db}")

    print("\n1) @机器人 发一条消息")
    processor_impl.do(sdk_event("om_real_1", "@_user_1 后端 帮我看下 RJ-120 的进展"))
    wait_jobs(service.processor)
    check(
        any("已受理" in r["text"] for r in fake.replies),
        "回执先发出（已受理，正在创建任务…）",
    )
    check(
        any("RJ-1201" in r["text"] for r in fake.replies),
        "建单成功后回帖带 issue 编号 RJ-1201",
    )
    log = cli_log.read_text(encoding="utf-8")
    check("issue create" in log, "调用了 multica issue create")
    check("--description-file" in log, "描述走 --description-file，不进 argv")
    check("帮我看下 RJ-120 的进展" in log, "issue 描述含原消息全文")
    check("applink.feishu.cn/client/message/link/open?message_id=om_real_1" in log, "issue 描述含飞书消息链接")
    check("ou_sender" in log, "issue 描述含发起人")

    print("\n2) 飞书重推同一条消息（message_id 相同）")
    before = len(fake.replies)
    processor_impl.do(sdk_event("om_real_1", "@_user_1 后端 帮我看下 RJ-120 的进展"))
    wait_jobs(service.processor)
    check(len(fake.replies) == before, "重推不产生任何新回帖")
    check(cli_log.read_text(encoding="utf-8").count("issue create") == 1, "重推不建第二个 issue")

    print("\n3) 群消息未 @机器人 被忽略")
    before = len(fake.replies)
    processor_impl.do(sdk_event("om_no_mention", "大家好", mentions_bot=False))
    wait_jobs(service.processor)
    check(len(fake.replies) == before, "未 @ 的消息静默忽略")
    check(cli_log.read_text(encoding="utf-8").count("issue create") == 1, "未 @ 的消息不建 issue")

    print("\n4) post 富文本消息")
    post = json.dumps(
        {
            "title": "发布单检查",
            "content": [
                [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 看下这个发布单"}],
                [{"tag": "a", "text": "链接", "href": "https://example.test/1"}],
            ],
        },
        ensure_ascii=False,
    )
    processor_impl.do(sdk_event("om_post_1", "", message_type="post", content=post))
    wait_jobs(service.processor)
    log = cli_log.read_text(encoding="utf-8")
    check("TITLE=发布单检查" in log, "post 标题取首个非空行")
    check("看下这个发布单" in log, "post 正文被解析")

    print("\n5) CLI 失败必须回帖说明")
    processor_impl.do(sdk_event("om_fail_1", "@_user_1 这件事会失败"))
    wait_jobs(service.processor)
    check(any("创建任务失败" in r["text"] for r in fake.replies), "CLI 失败回帖说明原因")

    print("\n6) 回执发送失败 -> outbox 重试")
    fake.fail_replies = 1
    processor_impl.do(sdk_event("om_retry_1", "@_user_1 重试测试"))
    wait_jobs(service.processor)
    time.sleep(0.2)
    drained = replier.drain()
    check(drained >= 1, f"outbox 重试投递成功（{drained} 条）")
    check(any("om_retry_1" in r["path"] for r in fake.replies), "重试后回帖落在原消息线程")

    print("\n7) 结果回帖（issue -> 原话题）")
    from bridge.http_server import make_server

    httpd = make_server("127.0.0.1", 0, service)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    import http.client

    def get_json(path: str) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", path, headers={"Authorization": "Bearer notify-token"})
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return {"status": response.status, **body}

    pending = get_json("/internal/pending-results")
    listed = [item["message_id"] for item in pending.get("results", [])]
    check(pending["status"] == 200, "GET /internal/pending-results 200")
    check("om_real_1" in listed, "未回帖的 issue 出现在 pending 列表")
    check(
        get_json("/internal/pending-results")["status"] == 200,
        "pending 列表可重复读取（未消费不改变状态）",
    )

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(
        "POST",
        "/internal/reply",
        body=json.dumps({"issue_id": "11111111-2222-3333-4444-555555555501", "text": "RJ-1201 已完成"}),
        headers={"Authorization": "Bearer notify-token", "Content-Type": "application/json"},
    )
    response = connection.getresponse()
    payload = json.loads(response.read())
    connection.close()
    check(response.status == 200 and payload.get("ok"), "POST /internal/reply 200")
    check(any("RJ-1201 已完成" == r["text"] for r in fake.replies), "结果回到原 message_id 话题")
    check(payload.get("state") == "relayed", "回帖成功置为 relayed")
    after = get_json("/internal/pending-results")
    check("om_real_1" not in [i["message_id"] for i in after.get("results", [])], "relayed 后不再出现在 pending 列表")
    httpd.shutdown()
    httpd.server_close()
    service.close()
    store.close()

    print("\n8) 重启后不重复建单")
    before_count = cli_log.read_text(encoding="utf-8").count("issue create")
    store2 = BridgeStore(str(state_db))
    replier2 = OutboxReplier(feishu, store2, max_attempts=3, base_delay=0.1)
    service2, _ = build(config, store2, replier2, feishu)
    processor_impl2 = service2.processor
    track_jobs(service2.processor)
    result = processor_impl2.accept_envelope(
        {
            "header": {"event_id": "ev_after_restart", "event_type": "im.message.receive_v1", "token": ""},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_real_1",
                    "chat_id": "oc_example_chat",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": json.dumps({"text": "@_user_1 后端 帮我看下 RJ-120 的进展"}, ensure_ascii=False),
                    "mentions": [{"key": "@_user_1", "name": "小飞", "id": {"open_id": "ou_bot"}}],
                },
            },
        }
    )
    service2.processor.close()
    store2.close()
    check(result.reason == "duplicate", "重启后同一 message_id 判为 duplicate")
    check(
        cli_log.read_text(encoding="utf-8").count("issue create") == before_count,
        "重启后没有新建 issue",
    )

    print("\n9) sqlite 映射持久化")
    with sqlite3.connect(state_db) as connection:
        row = connection.execute(
            "SELECT message_id, issue_id, issue_identifier FROM messages WHERE message_id = ?",
            ("om_real_1",),
        ).fetchone()
    check(
        row == ("om_real_1", "11111111-2222-3333-4444-555555555501", "RJ-1201"),
        "message_id <-> issue 映射在 sqlite 中",
    )

    print("\n10) 出站 /internal/notify 仍可用")
    service3_store = BridgeStore(str(state_db))
    service3, _ = build(config, service3_store, OutboxReplier(feishu, service3_store), feishu)
    result = service3.handle_notify(
        "Bearer notify-token",
        json.dumps({"text": "日报", "link": "https://multica.test/issues/111"}, ensure_ascii=False).encode(),
    )
    check(result.status == 200 and fake.sends, "出站推送成功")
    service3.close()
    service3_store.close()

    server.shutdown()
    server.server_close()
    shutil.rmtree(workdir, ignore_errors=True)

    print()
    if FAILURES:
        print(f"E2E FAILED: {len(FAILURES)} assertion(s)")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("E2E OK: all assertions held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
