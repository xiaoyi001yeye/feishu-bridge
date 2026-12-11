# feishu-bridge

飞书 ⇄ Multica 中转服务。

- **入站**：群里 @机器人 说一句话 → 同一话题回「已受理」→ 建 Multica issue 并派 agent →
  回帖 issue 编号；任务完成后结果回原话题。
- **出站**：Multica agent / 定时任务调 `POST /internal/notify` → 发到飞书群。

入站默认走**飞书长连接（WebSocket）**：应用主动向外拨号收事件，**不需要公网 IP、
域名、证书或反向代理**。这也是在没有公网入口的私有网络里能跑通入站的关键。

## 架构

```
飞书群 --@机器人--> 飞书开放平台 ==WebSocket 长连接（出站拨号）==> feishu-bridge
                                                              |-- im.message.receive_v1
                                                              |-- @bot / 群 / 发送人 过滤
                                                              |-- message_id 幂等（sqlite）
                                                              |-- 先回执，再建单
                                                              `-- multica issue create
notifier  --GET /internal/pending-results--> 取「已建单、未回帖」任务
          --POST /internal/reply--> feishu-bridge --im/v1/messages/{message_id}/reply--> 原话题
定时/广播 --POST /internal/notify--> feishu-bridge --im/v1/messages--> 群
```

关键设计：

- **回执在传输线程里同步发出**：收到消息立即回「已受理，正在创建任务…」，建单才进
  后台线程池。池被慢 CLI 占满时，回执也不会排队等待。
- **幂等键是 `message_id`**（不是 `event_id`）：飞书重推、长连接重连、正常重启都不会
  建第二个 issue。`message_id ↔ issue` 映射也落同一张表，用于结果回帖与追责。
- **至少一次（at-least-once）**：认领后未绑定 issue 的记录，无论多新，重启时都会重放
  ——已经回执过的消息绝不静默丢。代价是「CLI 建单成功」与「写回 issue_id」之间的极窄
  窗口被杀会重复建一次；`messages.message_id` 是对账用的去重键。已经绑定 issue 的记录
  永不重放。
- **单实例锁**：启动时对 `<DEDUPE_DB_PATH>.lock` 取 `flock`，第二个进程直接退出（状态 3），
  避免两个进程同时重放、同时建单。进程被 SIGKILL 时锁由内核释放，不会残留。
- **结果回帖状态机**：`pending → claimed → relayed`。`/internal/reply` 原子认领，成功
  （投递或已可靠入 outbox）才置 `relayed`；`claimed` 超过
  `FEISHU_RESULT_CLAIM_TIMEOUT_SECONDS`（默认 600s）可被重新认领。推模式与内置 poller
  共用这套认领，**同一时刻不会并发双发**；但结果回帖本身是 **at-least-once**：飞书已收帖、
  在 `mark_result_relayed` 前崩溃或写库失败，超过认领超时会再回一次（见「已知限制」；
  兜底 poller 的状态公告同样有这个窗口）。
- **兜底 poller 只回状态、不关结果**：poller 用独立字段 `status_relayed_at` /
  `status_relayed_status` 记录「已经回过的状态」，**绝不置 `result_relayed`**。因此
  `in_review` 回过状态后，任务转 `done` 时推模式仍能补最终结论；同一状态不重复回，
  状态发生变化才再回一次。
- **失败不静默**：权限不足 / CLI 失败 / 解析失败都会回帖说明；回帖本身失败会进
  sqlite outbox，指数退避重试（默认 5 次）。
- **凭据只从环境变量读**，不落盘、不写日志；日志里的 app id / secret 打码。调 `multica`
  子进程时只透传 `PATH`/`HOME`/`LANG`/`TZ`/`MULTICA_*`，`FEISHU_APP_SECRET`、
  `FEISHU_NOTIFY_TOKEN` 不会进入子进程环境。

## 事件端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/internal/notify` | 出站推送，`Authorization: Bearer $FEISHU_NOTIFY_TOKEN` |
| GET | `/internal/pending-results` | 列出「issue 已建、结论未回帖」的记录，供 notifier 取任务 |
| POST | `/internal/reply` | 结果回帖到原话题（原子认领 + 置 relayed），body：`{issue_id?, message_id?, text}` |
| GET | `/healthz` | 存活 + 长连接状态（connected / reconnects / last_error） |
| POST | `/feishu/event` | 旧公网回调，仅 `FEISHU_INBOUND_TRANSPORT=http/both` 时存在 |

推模式：`FeishuNotifier` 先 `GET /internal/pending-results`（同样的 Bearer），拿到
`message_id` / `issue_id` / `identifier`，自己判断任务是否已给出结论，再 POST
`/internal/reply`。`/internal/reply` 只给 `issue_id` 时会查 sqlite 里的 `message_id` 映射，
agent 不需要自己记飞书消息 ID：

```bash
curl -s -X POST 127.0.0.1:8080/internal/reply \
  -H "Authorization: Bearer $FEISHU_NOTIFY_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"issue_id":"<uuid>","text":"RJ-1201 已完成：……"}'
```

## 配置

全部通过环境变量，参考 `config.example.env`。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `FEISHU_APP_ID` | 是 | 自建应用 App ID |
| `FEISHU_APP_SECRET` | 是 | 自建应用 App Secret（只从环境读） |
| `FEISHU_BOT_OPEN_ID` | 是 | 机器人 open_id；用来判断是否 @ 了机器人、过滤机器人自己 |
| `FEISHU_DEFAULT_AGENT` | 是 | 默认接收人（不写死；未命中路由时用它） |
| `FEISHU_ALLOWED_CHAT_IDS` | 是 | 允许的群，逗号分隔；为空直接启动失败（fail closed） |
| `FEISHU_ALLOWED_OPEN_IDS` | 否 | 允许的发送人 open_id；为空=白名单群内不限 |
| `FEISHU_REQUIRE_BOT_MENTION` | 否 | 默认 `true`；关掉会把群内所有消息都变任务 |
| `FEISHU_INBOUND_TRANSPORT` | 否 | `ws`（默认）/ `http` / `both` |
| `FEISHU_VERIFY_TOKEN` | http/both | 旧回调验签用；ws 模式不需要 |
| `FEISHU_ENCRYPT_KEY` | 否 | 旧回调加密事件用；ws 模式不需要 |
| `FEISHU_ROUTE_RULES` | 否 | 关键字路由，如 `后端=BackendDev,前端=FrontendDev` |
| `FEISHU_MESSAGE_LINK_TEMPLATE` | 否 | 写进 issue 描述的飞书消息链接模板；必须含 `{message_id}`，否则启动失败 |
| `FEISHU_API_BASE` | 否 | 默认 `https://open.feishu.cn`；私有化部署时改成自建域名 |
| `MULTICA_CLI_PATH` | 否 | `multica` 可执行文件路径（systemd 下写绝对路径） |
| `MULTICA_WORKSPACE_ID` | 是 | workspace UUID；`--assignee <名字>` 需要 workspace 上下文才能解析接收人 |
| `MULTICA_ISSUE_URL_TEMPLATE` | 否 | 回帖 issue 链接模板；配置了就必须含 `{id}`，否则启动失败 |
| `FEISHU_NOTIFY_TOKEN` | 是 | `/internal/notify`、`/internal/reply`、`/internal/pending-results` 的 Bearer token |
| `DEDUPE_DB_PATH` | 否 | 默认 `/var/lib/feishu-bridge/state.db`；同目录下 `state.db.lock` 是单实例锁 |
| `MESSAGE_STALE_SECONDS` | 否 | 进程内认领的重投回收窗口，默认 300；**不再限制启动重放** |
| `OUTBOX_MAX_ATTEMPTS` / `OUTBOX_BASE_DELAY_SECONDS` | 否 | 回帖重试，默认 5 次 / 2s 起 |
| `WS_BACKOFF_INITIAL_SECONDS` / `WS_BACKOFF_MAX_SECONDS` | 否 | 外层重连退避，默认 1s ~ 30s |
| `FEISHU_RESULT_POLL_ENABLED` | 否 | 内置兜底轮询，默认关；开启后与推模式共用认领 |
| `FEISHU_RESULT_POLL_INTERVAL_SECONDS` | 否 | 兜底轮询间隔，默认 60 |
| `FEISHU_RESULT_CLAIM_TIMEOUT_SECONDS` | 否 | 结果回帖认领超时，默认 600 |
| `LISTEN_HOST` / `LISTEN_PORT` | 否 | 内部 HTTP，默认 `127.0.0.1:8080` |
| `LOG_LEVEL` / `WS_LOG_LEVEL` | 否 | 默认 `INFO` |

建 issue 用 **multica CLI**（`"$MULTICA_CLI_PATH" issue create --title ... --description-file ... --output json`），
要求进程环境里有可用的 Multica 凭据。描述正文走临时文件，不出现在命令行/进程列表。
`FEISHU_DEFAULT_AGENT` / `FEISHU_ROUTE_RULES` 里写的是 agent **名字**（如 `Mika`），CLI 必须
先知道在哪个 workspace 里解析，所以还要设 `MULTICA_WORKSPACE_ID`（见部署段与故障排查）。

## 本地运行

```bash
cd feishu-bridge
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.example.env .env && $EDITOR .env      # 填真实值
set -a && . ./.env && set +a
.venv/bin/python -m bridge
```

健康检查：

```bash
curl -s 127.0.0.1:8080/healthz
# {"ok":true,"service":"feishu-bridge","version":"0.2.0",
#  "outbox":{},"inbound_transport":"ws",
#  "long_connection":{"transport":"ws","running":true,"connected":true,
#                    "ever_connected":true,"link":"up","healthy":true,
#                    "stale":false,...}}
```

`long_connection` 字段的含义（**别把 `running` 当成「已连上」**）：

| 字段 | 含义 |
| --- | --- |
| `running` | 本进程正在监督 SDK 客户端。`Client.start()` 在整个连接生命周期内阻塞并内部重连，**它返回前一直为 `true`，不代表 socket 活着** |
| `connected` | `true` = 已收到事件或 SDK 报告重连成功；`null` = 刚启动、还没看到任何证据；`false` = SDK 报告连接丢失 |
| `ever_connected` | 本进程是否**曾经**拿到过链路证据（事件或重连成功）。只 `running=true` 不算 |
| `link` | `stopped` / `unknown` / `up` / `reconnecting` 的汇总 |
| `healthy` | 告警应盯这个：`running` **且** `ever_connected` **且** `connected != false` **且**未处于重连中。刚启动未连上也是 `false` |
| `stale` | 距最近一次事件（或启动 / 重连成功，取三者最大值）超过 `WS_STALE_AFTER_SECONDS`（默认 300s）。**只是提示**：安静的群本来就没有事件，`stale=true` 不等于链路已死 |
| `sdk_callbacks` | `true` = 已订阅 SDK 的 `on_reconnecting`/`on_reconnected`；`false` = 当前 `lark-oapi` 版本没有该回调，此时只能靠 `stale` + 日志判断 |

> 断开判定：`lark-oapi` 1.9.0 在每次重连前调用 `on_reconnecting`、连回后调用 `on_reconnected`，
> 我们据此把 `connected=false` / `healthy=false`；`Client.start()` 在重连期间不会返回，所以没有
> 这个回调时**不能**仅凭 `running=true` 判活。

## 测试（离线，不触网、不调真实 CLI）

```bash
cd feishu-bridge
python3 -m unittest discover -s tests -t . -v          # 227 个用例
python3 tests/e2e_offline.py                          # 假飞书 + 假 multica CLI 端到端
```

`tests/e2e_offline.py` 会起一个假的飞书开放平台（token / reply / 发消息）和一个假的
`multica` 脚本，用真实的 `lark-oapi` 事件对象走完：收消息 → 回执 → 建单 → 描述校验 →
重推幂等 → 未 @ 忽略 → post 解析 → CLI 失败回帖 → outbox 重试 → 结果回帖 → 重启不重复建单。
需要 `lark-oapi` 已安装（`PYTHONPATH` 指向安装目录即可）。

## 部署

**systemd（推荐）**：

```bash
sudo ./deploy/install.sh        # 建用户/目录、venv、装 unit 与 logrotate
sudo $EDITOR /etc/feishu-bridge/bridge.env
# 必须填 MULTICA_WORKSPACE_ID：FEISHU_DEFAULT_AGENT / 路由规则用 agent 名字时，
# CLI 需要 workspace 上下文才能把 --assignee <名字> 解析成接收人
# 首次：用 PAT 登录（服务账号自己的 HOME 下保存凭据）
sudo -u feishu-bridge HOME=/var/lib/feishu-bridge multica login --token "mul_xxx"
# 自检：确认凭据可用
sudo -u feishu-bridge HOME=/var/lib/feishu-bridge multica auth status
sudo systemctl restart feishu-bridge
curl -s 127.0.0.1:8080/healthz
```

- `deploy/feishu-bridge.service`：`Restart=always`，日志 `append:/var/log/feishu-bridge/bridge.log`
- `deploy/logrotate-feishu-bridge.conf`：每日轮转、保留 14 天、`copytruncate`
- 状态库 `/var/lib/feishu-bridge/state.db` 必须持久化，否则重启后幂等失效

**容器**：`Dockerfile` 已提供（镜像内不含 `multica` CLI，需要挂载或在基础镜像里安装，
并把 `MULTICA_CLI_PATH` 指过去）。容器内长连接同样无需映射端口，`EXPOSE 8080` 只是内部
健康检查/notify 用。

### 飞书开放平台（必做，缺一不可）

1. 「事件与回调」→ 订阅方式选 **使用长连接接收事件**（无需填 URL）。
2. 添加事件 `im.message.receive_v1`。
3. 权限管理开通 `im:message.group_at_msg`（群内 @机器人）与 `im:message`（发消息）。
4. **创建版本并发布**——改权限/事件后不发版不生效。
5. 把机器人拉进目标群；群 `chat_id` 填 `FEISHU_ALLOWED_CHAT_IDS`。
6. App Secret 放进 `/etc/feishu-bridge/bridge.env`（不进仓库、不进评论）。

### 故障排查

- `multica issue create failed (exit 1): resolve assignee: workspace ID is required to
  resolve assignees; use --workspace-id or set MULTICA_WORKSPACE_ID`
  → `bridge.env` 缺 `MULTICA_WORKSPACE_ID`。`FEISHU_DEFAULT_AGENT` / `FEISHU_ROUTE_RULES`
  写的是 agent 名字，CLI 必须先知道在哪个 workspace 里解析接收人；填上 workspace UUID
  后 `systemctl restart feishu-bridge`。bridge 只向 CLI 子进程透传 `MULTICA_*` 变量，
  所以写在 `bridge.env` 里子进程就能拿到。回帖里的「创建任务失败：…」文案即来自这条错误。
- 群里 @机器人 完全无回执 → 用 `sudo tail -f /var/log/feishu-bridge/bridge.log` 看是否有
  `ignored message from non-whitelisted chat`（白名单）或长连接未连上的告警；unit 用的是
  `append:`，应用日志不进 journal。`curl -s 127.0.0.1:8080/healthz` 的
  `long_connection.link` 可确认链路状态。

## 重连与重启语义

| 场景 | 行为 |
| --- | --- |
| 长连接断开 | SDK 内部自动重连；外层再兜底一层，`1s→2s→4s…→30s` 重建客户端 |
| 进程重启 | 状态库保留；已建单的 `message_id` 不会重放 |
| 崩溃在建单之前 | **无论多久**，启动时重放（至少一次）；已回执的消息不会被静默丢 |
| 同一状态库启动第二个进程 | `flock` 冲突，退出码 3，不会并发重放 |
| 飞书重推 | 命中 `message_id` 幂等；若原消息正在重放，按 in-flight 判重复 |
| 结果回帖 | `pending → claimed → relayed`；`/internal/reply` 与内置 poller 共用认领，同一时刻不并发双发；结果回帖本身 at-least-once（飞书已收帖、置 relayed 前崩溃会再回一次） |
| 回帖失败 | 进 outbox，指数退避重试；达到上限记 ERROR 日志 |

### 状态库升级（0.1.0 / 旧 0.2.0 → 当前）

状态库 `/var/lib/feishu-bridge/state.db` 只做**加表 / 加列的向后兼容升级**，不删数据：

- **0.1.0** 只有 `seen_events`（HTTP 回调幂等）。升级到当前版本时，启动会自动 `CREATE TABLE IF NOT EXISTS`
  补出 `messages` / `outbox`，旧 `seen_events` 原样保留。
- **早期 0.2.0 开发库** 的 `messages` 可能缺少 `issue_id` / `result_relayed` / `result_state` / `claimed_at` 等后加列。启动时
  `_ensure_columns()` 用 `PRAGMA table_info` 比对并 `ALTER TABLE ... ADD COLUMN` 补齐（现有行取默认值），
  随后再建索引，避免「no such column」。
- 这个兼容路径有单测覆盖（`tests/test_store.py::RestartTest::test_old_database_upgrades_in_place_without_losing_rows`）。
- **生产数据说明**：0.2.0 目前只在个人分支验证，团队没有生产库；因此没有不可逆破坏性迁移。若将来
  状态机语义再变，需要单独设计数据迁移脚本而不是依赖本路径。

## 已知限制 / 边界

- 只处理 `text` 与 `post`（富文本）消息；图片/文件回一句提示改用文本。
- 发送人真名需要通讯录权限；issue 描述里目前记 `open_id`（`sender_name` 留空）。
- 结果回帖默认**推模式**：`FeishuNotifier`（或拥有任务的 agent）读
  `/internal/pending-results` 后调 `/internal/reply`。`FEISHU_RESULT_POLL_ENABLED=true`
  才启用内置兜底轮询；它与推模式共用 `pending → claimed → relayed` 认领，同一时刻不会并发
  双发，但结果回帖本身是 at-least-once（见下）。兜底轮询只回 issue 编号、状态和链接，
  不读取/搬运评论结论（结论由推模式投递），且**不置 `result_relayed`**：`in_review` 回过
  状态后，`done` 时推模式仍能补最终结论。
- **结果回帖自身也是 at-least-once**：飞书已经收帖、但 `mark_result_relayed` 之前进程崩溃
  或写库失败时，该记录超过 `FEISHU_RESULT_CLAIM_TIMEOUT_SECONDS` 后会被重新认领，从而再
  回一次。兜底 poller 的**状态公告同样有这个窗口**：飞书已收帖、但在写
  `status_relayed_at` / `status_relayed_status` 之前崩溃，同一个状态超过 600s 后会被重新
  认领并再公告一次。认领只保证「同一时刻不并发双发」，不保证「历史上只发一次」。
- **CLI 失败是终态**：`multica issue create` 非零退出会回帖「创建任务失败…」，并把
  `message.status` 置 `failed`，**不自动重试**（避免死循环），用户需要重新 @机器人 发起。
  若 CLI 超时但实际已经建单，bridge 拿不到 `issue_id`、无法把该 issue 与飞书消息绑定，
  这个 issue 的结果**不会回帖**；需要人工用 `messages.message_id` 对账。
- **数据保留**：`messages` 与 `outbox` 目前只增不删（`seen_events` 按 TTL 清理）。长期运行
  需要外部归档/清理策略，本版本不提供自动清理任务；`result_state` 只影响是否再回帖，
  不会删除历史。
- 加密事件解密（AES）只在旧 HTTP 回调路径使用；长连接由 SDK 处理帧与 ping/pong。
- 未做飞书富文本卡片（interactive card），回帖是纯文本 + 链接。
- 群白名单为空即拒绝所有入站（fail closed）；`/internal/notify` 也拒绝白名单外的 `chat_id`，
  不会被当成任意群发消息的代理。
- **至少一次（at-least-once）**：`message_id` 幂等保证「重推/重连/正常重启」不重复建单；
  但为了不静默丢消息，启动会无条件重放所有未绑定 issue 的认领。建单侧的重复窗口是进程恰好
  在「CLI 已建单成功」与「把 issue_id 写回 sqlite」之间被杀掉（毫秒级），此时重启可能多建一个
  issue。要彻底消除得让建单接口支持幂等键，属于 Multica CLI 能力边界；运维侧可用
  `messages.message_id` 对账。
- 若飞书侧权限完全不可用（连回帖都 403），回执只能进 outbox 并最终记 ERROR 日志；没有第二通道
  可以再通知用户。

