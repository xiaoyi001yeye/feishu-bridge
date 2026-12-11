# feishu-bridge 0.2.0 — 接口契约（结果回推）

范围：入站改为飞书**长连接**后的对外契约。前端无接口；消费方是「测试（接口用例）」与
「agent/autopilot（结果回帖、出站推送）」。

## 1. 入站：飞书 → bridge（不是 HTTP）

| 项 | 值 |
| --- | --- |
| 传输 | WebSocket 长连接，由 bridge 主动拨号 `https://open.feishu.cn/callback/ws/endpoint` |
| 事件 | `im.message.receive_v1` |
| 认证 | 应用凭据（`app_id`/`app_secret`）+ 平台侧已发布的事件订阅；无公网回调、无 verify token |
| 幂等键 | `message_id`（落 sqlite，跨重连/重启生效） |
| 来源限制 | `chat_id ∈ FEISHU_ALLOWED_CHAT_IDS`；发送人可选白名单；必须 @ 机器人；丢弃 `sender_type=app` 与机器人自身 open_id |
| 消息类型 | `text`、`post`；其它类型回帖提示 |

处理结果（内部 gate reason，用于日志/测试断言，不是 HTTP 响应）：

| reason | 含义 | 是否回帖 |
| --- | --- | --- |
| `accepted` | 已认领并排队建单 | 是（先回执） |
| `duplicate` | `message_id` 重复 | 否 |
| `chat not allowed` / `sender not allowed` / `not addressed to bot` / `not a group message` | 过滤 | 否 |
| `unsupported message type` | 非 text/post | 是（提示改用文本） |
| `empty text` | 去掉 @ 后为空 | 是（提示描述需求） |
| `ignored event type` | 非 `im.message.receive_v1` | 否 |
| `bridge is shutting down` | 未认领即拒绝；认领后才进入关停则已回执并重启重放 | 未认领：否；已认领：是（回「服务正在重启…」） |

## 2. `POST /internal/notify` — 出站推送

鉴权：`Authorization: Bearer $FEISHU_NOTIFY_TOKEN`

请求：

```json
{ "text": "构建完成", "link": "https://multica.test/issues/xxx", "chat_id": "oc_..." }
```

- `text` 必填，非空；
- `link` 可选，若不在 `text` 中则追加一行；
- `chat_id` 可选，缺省用白名单里排序第一的群；必须是白名单群。

响应：

| 状态 | body | 说明 |
| --- | --- | --- |
| 200 | `{"ok":true,"message_id":"om_..."}` | 飞书返回 message_id 才算成功 |
| 401 | `{"ok":false,"error":{"code":"unauthorized"}}` | token 缺失/错误 |
| 400 | `{"ok":false,"error":{"code":"text_required"}}` | 文本为空 |
| 403 | `{"ok":false,"error":{"code":"chat_not_allowed"}}` | 群不在白名单 |
| 502 | `{"ok":false,"error":{"code":"feishu_send_failed","detail":"...","feishu_code":99991663}}` | 飞书侧失败，透传错误码 |

## 3. `GET /internal/pending-results` — 推模式取任务（新增）

鉴权：`Authorization: Bearer $FEISHU_NOTIFY_TOKEN`

列出「issue 已建、结果尚未回帖」的记录，供 `FeishuNotifier` 每 5 分钟扫描；列表本身
**不认领**，可重复读取。

```json
{
  "ok": true,
  "count": 1,
  "results": [
    {
      "message_id": "om_xxx",
      "issue_id": "01234567-89ab-cdef-0123-456789abcdef",
      "identifier": "RJ-1201",
      "state": "pending",
      "claimed_at": 0
    }
  ]
}
```

| 状态 | 说明 |
| --- | --- |
| 200 | 正常返回（可能为空列表） |
| 401 | token 缺失/错误 |

`state` 为 `pending` 或超过认领超时的 `claimed`；`relayed` 永不返回。

## 4. `POST /internal/reply` — 结果回帖到原话题

鉴权同上。

请求：

```json
{ "issue_id": "01234567-89ab-cdef-0123-456789abcdef", "text": "RJ-1201 已完成：……" }
```

- `text` 必填；
- `message_id` 与 `issue_id` 至少给一个；只给 `issue_id` 时用 sqlite 的
  `message_id ↔ issue` 映射反查；
- 对已建单的记录执行原子认领 `pending → claimed`；成功（投递成功，或已可靠写入 outbox）
  后置 `relayed`。推模式与内置 poller 共用这套认领，**同一结果只回一次**。

响应：

| 状态 | body | 说明 |
| --- | --- | --- |
| 200 | `{"ok":true,"delivered":true,"state":"relayed"}` | 已投递并置 relayed |
| 200 | `{"ok":true,"delivered":false,"state":"relayed"}` | 已可靠入 outbox 后台重试（不丢），同样置 relayed |
| 200 | `{"ok":true,"delivered":false,"state":"relayed"}` | 该记录此前已 relayed，幂等返回，不重复回帖 |
| 400 | `{"ok":false,"error":{"code":"text_required"}}` | 文本为空 |
| 400 | `{"ok":false,"error":{"code":"message_id_or_issue_id_required"}}` | 两个 ID 都没给 |
| 401 | `{"ok":false,"error":{"code":"unauthorized"}}` | token 缺失/错误 |
| 404 | `{"ok":false,"error":{"code":"message_not_found"}}` | issue 没有对应的飞书记录 |
| 409 | `{"ok":false,"error":{"code":"result_claimed","state":"claimed"}}` | 另一个消费方持有未过期认领 |
| 503 | `{"ok":false,"error":{"code":"reply_enqueue_failed","detail":"..."}}` | outbox 入队本身失败；认领已释放，可重试 |

## 5. `GET /healthz`

```json
{
  "ok": true,
  "service": "feishu-bridge",
  "version": "0.2.0",
  "outbox": {"pending": 0},
  "inbound_transport": "ws",
  "long_connection": {
    "transport": "ws",
    "running": true,
    "connected": true,
    "ever_connected": true,
    "link": "up",
    "healthy": true,
    "reconnecting": false,
    "stale": false,
    "stale_after": 300.0,
    "seconds_since_event": 12.5,
    "reconnects": 0,
    "sdk_reconnects": 0,
    "sdk_callbacks": true,
    "attempts": 1,
    "last_event_at": 1796894579.0,
    "last_start_at": 1796894579.0,
    "last_reconnected_at": 1796894579.0,
    "last_error": ""
  }
}
```

字段语义：

| 字段 | 含义 |
| --- | --- |
| `running` | 本进程在监督 SDK 客户端；`Client.start()` 阻塞并在内部重连，**`running=true` 不代表 socket 活着** |
| `connected` | `true` 已收到事件或 SDK 报重连成功；`null` 刚启动无证据；`false` SDK 报连接丢失 |
| `ever_connected` | 本进程是否曾经拿到过链路证据；仅 `running=true` 不算 |
| `link` | `stopped` / `unknown` / `up` / `reconnecting` |
| `healthy` | **告警字段**：`running` 且 `ever_connected` 且 `connected != false` 且未重连。刚启动未连上、断线、重连中均为 `false` |
| `reconnecting` | SDK 调用了 `on_reconnecting` 且尚未 `on_reconnected` |
| `stale` | 距最近事件/启动/重连成功超过 `WS_STALE_AFTER_SECONDS`；**只是提示**，静默群也会 stale |
| `sdk_callbacks` | `lark-oapi` 是否提供重连回调；`false` 时只能靠 `stale` + 日志 |

## 6. `POST /feishu/event`（旧回调，默认不存在）

仅 `FEISHU_INBOUND_TRANSPORT=http|both` 时启用；ws 模式返回 404。
契约与入站契约相同（url_verification / 验签 / 解密 / verify token）。

## 7. 建单行为（多态契约）

`"$MULTICA_CLI_PATH" issue create --title <首个非空行截60字> --assignee <agent> --description-file <tmp> --output json`

描述包含：原文全文、发起人 open_id、群 chat_id、`message_id`、飞书消息链接
（`FEISHU_MESSAGE_LINK_TEMPLATE`）。默认接收人 `FEISHU_DEFAULT_AGENT`，关键字路由
`FEISHU_ROUTE_RULES`。

## 8. 错误与重试

| 场景 | 行为 |
| --- | --- |
| 建单 CLI 失败 | 回帖「创建任务失败：<截断原因>」；`message.status=failed`，不自动重试（避免死循环） |
| 回帖失败 | 进 sqlite outbox，`2s→4s→8s…` 重试，默认 5 次；超限记 ERROR |
| 飞书限流 `99991400/99991401` | 客户端 1s/2s/4s 退避重试 |
| 飞书权限 `99991663/99991672`、HTTP 401/403 | 立即失败并透传 `feishu_code` |
| 长连接断开 | SDK 内部重连；外层兜底 1s→30s 重建 |
| 进程重启 | 已建单不重放；未绑定 issue 的认领**无论多新**启动时重放（at-least-once） |
| 同库启动第二个进程 | `flock` 冲突，退出码 3 |
| 结果回帖 | `pending → claimed → relayed`；认领超时默认 600s 后可被重新认领 |
| 配置模板非法 | `{message_id}` / `{id}` 校验失败即启动失败（退出码 2） |
