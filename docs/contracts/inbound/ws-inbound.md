# 飞书双向集成 · 入站 API 契约

| 项 | 值 |
| --- | --- |
| 创建者 | BackendDev（agent） |
| 时间 | 2026-12-10 |
| 版本 | 0.1.0 |
| 状态 | Draft（阻塞项确认后冻结） |
| 范围 | 群通知（出站）+ 机器人消息驱动任务系统（入站） |
| 上游设计 | 设计文档中的「建议架构」 |
| 实现 | `feishu-bridge/`（Python 3.9+ 标准库，单进程） |

> Confluence / Apifox 发布：本运行环境未安装 `multica-platform-confluence`、`multica-platform-jira`、`multica-platform-apifox` skill，无法自动发布。本文件与 `openapi.json` 随 issue 评论以附件交付，待平台 skill 可用后按 `multica-artifact-backend` 流程补发。

## 1. 概述

`feishu-bridge` 是飞书开放平台与 Multica 之间唯一的中转进程，范围：

- **入站**：接收飞书事件订阅回调，校验来源，把群消息转成 Multica issue 并回帖确认。
- **出站**：提供内部推送接口，供 agent / autopilot 把内容发到白名单内的飞书群。

不包含：飞书消息卡片渲染、issue 状态轮询、agent 调度（由 Multica 负责）。

## 2. 端点清单

| API-ID | 方法 | 路径 | 鉴权 | 对应 AC |
| --- | --- | --- | --- | --- |
| API-1 | POST | `/feishu/event` | 飞书 verify token +（可选）签名 | AC-1 |
| API-2 | POST | `/internal/notify` | `Authorization: Bearer <FEISHU_NOTIFY_TOKEN>` | AC-1、AC-2 |
| API-3 | GET | `/healthz` | 无 | 运维探活 |

## 3. 端点详情

### API-1 `POST /feishu/event`

飞书事件订阅回调地址。需公网 HTTPS；请求体上限 1 MiB。

**请求头（仅在配置 `FEISHU_ENCRYPT_KEY` 时强制）**

| 头 | 说明 |
| --- | --- |
| `X-Lark-Request-Timestamp` | 秒级时间戳，与服务器时间偏差须 ≤ `FEISHU_MAX_CLOCK_SKEW_SECONDS`（默认 300） |
| `X-Lark-Request-Nonce` | 随机串 |
| `X-Lark-Signature` | `hex(sha256(timestamp + nonce + encrypt_key + raw_body))` |

**请求体：URL 校验**

```json
{ "type": "url_verification", "challenge": "ajls384kdjx", "token": "<VERIFY_TOKEN>" }
```

**请求体：消息事件（v2）**

```json
{
  "schema": "2.0",
  "header": {
    "event_id": "ev_xxx",
    "event_type": "im.message.receive_v1",
    "token": "<VERIFY_TOKEN>",
    "create_time": "1700000000000"
  },
  "event": {
    "sender": { "sender_id": { "open_id": "ou_xxx" }, "sender_type": "user" },
    "message": {
      "chat_id": "oc_xxx",
      "message_id": "om_xxx",
      "message_type": "text",
      "content": "{\"text\":\"@_user_1 帮我看下 RJ-120 的进展\"}",
      "mentions": [
        { "key": "@_user_1", "name": "飞书小助手", "id": { "open_id": "ou_bot" } }
      ]
    }
  }
}
```

**响应**

| 场景 | HTTP | Body |
| --- | --- | --- |
| URL 校验成功 | 200 | `{"challenge": "<原样返回>"}` |
| 事件已受理 / 重复 / 忽略 | 200 | `{"code": 0}` |
| 重复事件 | 200 | `{"code": 0, "msg": "duplicate"}` |
| 非白名单群 | 200 | `{"code": 0, "msg": "chat not allowed"}` |
| 非白名单发送人 | 200 | `{"code": 0, "msg": "sender not allowed"}` |
| 机器人自己的消息 | 200 | `{"code": 0, "msg": "bot message ignored"}` |
| 非文本消息 | 200 | `{"code": 0, "msg": "unsupported message type"}`（并在群里回提示） |
| 其他事件类型 | 200 | `{"code": 0, "msg": "ignored event type"}` |
| 验签失败 / 时间戳过期 | 401 | `{"code": 401, "msg": "invalid signature"}` |
| verify token 不匹配 | 401 / 403 | `{"code": 401, "msg": "verify token mismatch"}` |
| 非法 JSON / 空 body | 400 | `{"code": 400, "msg": "..."}` |
| 密文但未配置 Encrypt Key / 解密失败 | 400 | `{"code": 400, "msg": "..."}` |
| body > 1 MiB | 413 | `{"code": 413, "msg": "body too large"}` |
| 进程正在关闭 | 503 | `{"code": 503, "msg": "bridge is shutting down"}` |

> 飞书只要求 3 秒内返回 200；「已受理」群回复、建 issue、回链均在后台线程完成，不占用回调响应时间。

**处理语义**

1. 全局：验签（若配置 Encrypt Key）→ 解密（若 `encrypt` 字段）→ verify token 校验。
2. `event_id` 幂等（SQLite，TTL 默认 24h）；重复直接 200，不再建单。
3. 白名单：`chat_id` 必须在 `FEISHU_ALLOWED_CHAT_IDS`；配置了 `FEISHU_ALLOWED_OPEN_IDS` 时发送人也必须在内。
4. 文本归一化：`@_user_<n>` 占位符替换为 `@name`，机器人自身 @ 删除。
5. 路由：`FEISHU_ROUTE_RULES` 关键字首个命中 → 对应 agent；否则 `FEISHU_DEFAULT_AGENT`（默认 Mika）。
6. 后台流程：回「已受理，正在创建任务…」→ `multica issue create` → 回「已创建 <identifier>：<标题>」+ issue 链接；失败回「创建任务失败：<原因>」。

**issue 内容映射**

| issue 字段 | 取值 |
| --- | --- |
| 标题 | 消息第一非空行，去 `#`，超 60 字截断并加 `…`；空消息回退 `飞书群消息创建的任务` |
| 描述 | 固定模板：来源说明 + 原始消息全文 + 发起人 open_id + `chat_id` + `message_id` + 群分享链接 |
| 指派 | 路由结果 agent |

### API-2 `POST /internal/notify`

供 agent / autopilot / 运维脚本推送消息到飞书群。仅允许白名单内的 `chat_id`，避免成为任意群发消息的开放代理。

**请求头**

| 头 | 说明 |
| --- | --- |
| `Authorization` | `Bearer <FEISHU_NOTIFY_TOKEN>`，常量时间比较 |

**请求体**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `text` | string | 是 | 消息正文，纯文本，建议 ≤ 20 行 |
| `chat_id` | string | 否 | 目标群；缺省为白名单内按字典序的第一个 |
| `link` | string | 否 | 附在正文末尾的链接；若正文已包含则不重复追加 |

**响应**

```json
{ "ok": true, "message_id": "om_xxx" }
```

| 场景 | HTTP | Body |
| --- | --- | --- |
| 发送成功（飞书返回 `message_id`） | 200 | `{"ok": true, "message_id": "om_..."}` |
| 未带 / 错误 token | 401 | `{"ok": false, "error": {"code": "unauthorized"}}` |
| `text` 为空 | 400 | `{"ok": false, "error": {"code": "text_required"}}` |
| JSON 非法 | 400 | `{"ok": false, "error": {"code": "invalid_json"}}` |
| `chat_id` 不在白名单 | 403 | `{"ok": false, "error": {"code": "chat_not_allowed"}}` |
| body > 1 MiB | 413 | `{"ok": false, "error": {"code": "body_too_large"}}` |
| 飞书失败（含权限/限流重试耗尽） | 502 | `{"ok": false, "error": {"code": "feishu_send_failed", "detail": "...", "feishu_code": 99991663}}` |

**发送语义**

- `tenant_access_token` 进程内缓存至过期前 60 秒，不落盘。
- `content` 以 `{"text": "..."}` JSON 字符串提交，`receive_id_type=chat_id`。
- 限流码 `99991400` / `99991401` 指数退避（1s、2s、4s，最多 3 次）；权限码 `99991663` / `99991672`、HTTP 401/403 立即失败，不重试。
- 飞书返回 `code=0` 但没有 `message_id` 视为失败，禁止上报成功。

### API-3 `GET /healthz`

```json
{ "ok": true, "service": "feishu-bridge", "version": "0.1.0" }
```

不检查飞书连通性与凭据有效性，避免探活触发限流；就绪判断由部署侧调用一次 `/internal/notify` 完成。

## 4. 通用约定

- 传输：HTTP/1.1，`Content-Type: application/json; charset=utf-8`，UTF-8。
- 时间：message 描述中的时间为飞书原始值；本服务不生成时间戳字段。
- 幂等：API-1 由 `event_id` 保证；API-2 依赖飞书自身消息 ID，不提供客户端幂等键（调用方重复调用会重复发送）。
- 请求体上限：1 MiB；无 `Content-Length` 返回 411。
- 访问日志不含请求体与凭据；密钥仅在启动日志中以 `redact()` 打码展示前 4 位。

## 5. 数据模型

| 存储 | 结构 | 说明 |
| --- | --- | --- |
| SQLite `seen_events` | `event_id TEXT PRIMARY KEY, seen_at REAL NOT NULL` | 入站事件幂等；每次写入前清理超过 `DEDUPE_TTL_SECONDS` 的记录 |

无其他持久化；token 与消息正文不落盘。

## 6. TDD / 测试映射

命令：`cd feishu-bridge && python3 -m unittest discover -s tests -t . -v`

| API-ID | 行为 | 测试 |
| --- | --- | --- |
| API-1 | URL 校验 challenge / token 错误 | `test_service.EventVerificationTest` |
| API-1 | 验签、时间窗、密文解密 | `test_crypto.*`、`test_service.EncryptedEventTest` |
| API-1 | `event_id` 幂等、重启后仍去重 | `test_service.FilteringTest.test_duplicate_event_is_not_dispatched_twice`、`test_dedupe.*` |
| API-1 | 群/发送人白名单、机器人消息、非文本消息 | `test_service.FilteringTest` |
| API-1 | @ 占位符归一化 + 关键字路由 | `test_text.*`、`test_service.FilteringTest.test_mention_is_stripped_before_routing` |
| API-1 | 先 ACK 后建单、建单失败回错 | `test_service.ProcessMessageTest` |
| API-1 | 标题截断/描述模板 | `test_text.TitleTest`、`test_text.DescriptionTest` |
| API-2 | Bearer 鉴权、text 必填、群白名单 | `test_service.NotifyTest` |
| API-2 | 限流重试、权限错误、缺 `message_id` 判失败 | `test_feishu.FeishuClientTest` |
| 全链路 | HTTP 层 411/413/404、真实 socket 收发 | `test_http_server.HttpServerTest` |
| 建单适配 | CLI argv 形状、描述走文件、错误脱敏 | `test_multica.MulticaCliClientTest` |

## 7. 修订记录

| 版本 | 日期 | 变更 |
| --- | --- | --- |
| 0.1.0 | 2026-12-10 | 初版：API-1 / API-2 / API-3，含幂等、白名单、重试与错误码 |
