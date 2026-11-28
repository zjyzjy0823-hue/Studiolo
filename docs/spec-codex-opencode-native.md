# Studiolo Codex / OpenCode 原生通道完整规格

> 版本：v1（2026-11-28）
> 目标：把 Codex 与 OpenCode 做成 Studiolo 的**一等原生通道**——机制齐全、接口齐全、事件齐全、可降级、可测试、不踩厂商政策红线。
> 配套文档：
> - `docs/inventory-codex-opencode-native.md`：Codex 110 个 ClientRequest / 10 个 ServerRequest / 87 个通知，OpenCode 162 个端点的逐项清单与状态
> - `docs/checklist-codex-opencode-native.md`：可勾选的实施清单

---

## 0. 文档定位

### 0.1 什么叫“做到最好”

不是“能聊天”就算接完。一个原生通道必须同时具备 6 条链路：

| 链路 | 要求 |
|---|---|
| 协议 | 官方文档化的 transport / method / endpoint，不抓 PTY、不反代、不剥字段 |
| 事件 | 流式文本、思考、计划、工具、diff、用量、状态、错误、结束，全部有归一事件 |
| 交互 | 审批、提问、表单、elicitation 都有请求/应答/超时/取消/已解决状态 |
| 会话 | 创建、恢复、分页、重命名、归档、删除、fork、revert、并发写者保护 |
| 恢复 | 断线重连、事件水位、快照对账、幂等、写操作不盲目重放 |
| 可测 | 版本矩阵、schema/OpenAPI 快照、录制 fixture、chaos 用例、验收标准 |

缺任何一条，都只能算“demo 接上了”，不能算“原生通道”。

### 0.2 非目标

- 不做 OAuth token 复用、反向代理、多账号轮换、绕过限额。
- 不替用户保存 ChatGPT / OpenCode 的登录凭据；登录态留在官方 CLI 自己的凭据文件里。
- 不接未文档化、可能随时消失的私有端点；experimental 端点必须标注并做降级。
- 不把 Codex/OpenCode 的全部长尾能力都塞进首版；但**每个官方能力组都要有明确的“接 / 不接 / 何时接”结论**，不能装作不存在。

### 0.3 术语

| 术语 | 含义 |
|---|---|
| Provider | Codex / OpenCode |
| Session | Studiolo 会话；对应 Codex `thread`、OpenCode `session` |
| Turn | 一次用户输入到代理完成 |
| Interaction | 需要用户应答的请求：审批、提问、表单、elicitation |
| Capability | 某 provider 在某版本下真实可用的能力位 |
| Generation | OpenCode 1.x / 2.x 两代 HTTP 契约 |
| Server request | 上游主动发给客户端的 JSON-RPC 请求（Codex） |
| Pending | 已发出、尚未应答的 interaction |

---

## 1. 设计原则

1. **Native-first**：只走官方协议。Codex 用 `codex app-server`；OpenCode 用 `opencode serve` 的 OpenAPI + SSE。
2. **一个归一事件模型**：UI 只认 Studiolo 事件，不认 provider 原始事件名；provider 差异在 adapter 内消化。
3. **每个请求都必须有答案**：审批/提问/elicitation 不允许“没有 UI 入口所以挂着”；未知阻塞请求必须返回安全错误或转成持久 interaction。
4. **能力靠探测，不靠猜版本**：`--version` 只是第一层；还要握手自述、端点探测、单次方法探测，结果按「连接 + 版本」缓存。
5. **读可重试，写不盲目重放**：prompt / permission / interrupt / revert 都是非幂等写操作；断线后先对账再决定。
6. **快照 + 水位**：事件只做增量；真相来自 session/message/context 快照与 `after` 水位。
7. **优雅降级**：缺方法、缺字段、HTML 200、503、SSE 断流、不可解码事件，都要有明确降级路径，不能静默成功或永久挂起。
8. **UI 永不悬空**：任何 pending interaction 都有超时、取消、离开页面后的持久入口。
9. **本地优先认证**：用户在自己机器上登录；Studiolo 只读状态、不存 token；商业化/托管另走 SIWC/API key。
10. **政策按部署形态判定**：本地/开源、商业/托管是两条政策线，代码里要有显式开关和文档。

---

## 2. 分层架构

```
┌──────────────────────────────────────────────────────────────┐
│ Vue 3 前端                                                    │
│  Fleet Chat / Interaction Center / Provider Panel / Quota     │
└───────────────────────────┬──────────────────────────────────┘
                            │ HTTP / WS
┌───────────────────────────▼──────────────────────────────────┐
│ FastAPI backend                                               │
│  fleet routes · session registry · interaction store          │
│  capability cache · quota cache · auth status                 │
└───────────────────────────┬──────────────────────────────────┘
                            │ daemon RPC
┌───────────────────────────▼──────────────────────────────────┐
│ agent-node daemon                                             │
│  NativeChannel runtime                                        │
│   ├─ CodexTransport   (stdio JSON-RPC, app-server)            │
│   ├─ OpenCodeTransport(HTTP + SSE, serve)                     │
│   ├─ EventNormalizer  (provider → canonical events)           │
│   ├─ RequestBroker    (server requests ↔ pending futures)     │
│   ├─ ApprovalEngine   (policy / rules / persistence)          │
│   ├─ CapabilityRegistry(version gates / probes / cache)       │
│   └─ SessionStore     (provider id ↔ Studiolo id, watermarks) │
└──────────────────────────────────────────────────────────────┘
```

### 2.1 组件职责

| 组件 | 职责 | 不做什么 |
|---|---|---|
| `CodexTransport` | spawn/kill app-server、JSONL 编解码、initialize、request/response、通知分发 | 不解释业务语义 |
| `OpenCodeTransport` | serve 生命周期、HTTP 客户端、SSE 连接、Basic auth、content-type 守卫 | 不决定 UI 状态 |
| `EventNormalizer` | 把 provider 事件映射成 canonical event；去重、排序、补 seq | 不直接推给前端 |
| `RequestBroker` | 维护 pending server request；应答路由；`serverRequest/resolved` 清理；超时 | 不决定审批策略 |
| `ApprovalEngine` | 模式、规则、会话级授权、持久化、风险提示 | 不直接发 HTTP |
| `CapabilityRegistry` | 版本探测、能力表、缓存、降级 | 不做业务请求 |
| `SessionStore` | provider session ↔ Studiolo session、watermark、运行状态 | 不缓存正文（正文按需回源） |

### 2.2 数据流

**发送一条消息：**

1. 前端 `POST /fleet/sessions/{id}/prompt`。
2. backend 校验 capability，转发 daemon。
3. daemon 通过 transport 发送 prompt/turn。
4. transport 收到事件 → normalizer → canonical event → backend → WS → 前端。
5. 遇到审批/提问 → RequestBroker 创建 pending → 前端 Interaction Center。
6. 用户应答 → `POST /fleet/interactions/{id}/respond` → broker → 上游。
7. 上游 `resolved`/turn 结束 → broker 清理，前端关闭卡片。

**断线重连：**

1. 前端带 `lastSeq` 重连。
2. backend 从事件缓冲补发；不足则读 session snapshot / history。
3. 对账：运行中的 turn 以 snapshot 为准；pending interaction 以 broker 为准；已完成 turn 以 message 快照为准。
4. 不重放写操作。

---

## 3. 统一接口契约

### 3.1 `NativeAgentAdapter` 方法表

现有 `AgentAdapter` 只有 chat/history/approval/worktree 等粗粒度方法；要支撑两个原生通道，需要扩展成下面的契约。**Tier 1 必做，Tier 2 按能力实现，Tier 3 可选。**

| 方法 | 语义 | Tier | Capability key |
|---|---|---|---|
| `probe() -> AdapterProbe` | 安装、版本、认证、能力、延迟 | 1 | — |
| `list_sessions(page, limit, cursor, query)` | 上游会话列表，游标分页 | 1 | `sessions` |
| `open_session(cwd, session_id?, worktree?, model?, agent?, mode?)` | 新建或打开 | 1 | `sessions` |
| `resume_session(session_id, exclude_turns=True)` | 恢复，不重放全量 | 1 | `resume` |
| `read_session(session_id)` | 读元数据/状态 | 1 | `sessions` |
| `get_history(session_id, limit, cursor)` | 有界历史，返回 `nextCursor/hasMore` | 1 | `history` |
| `rename_session / archive_session / unarchive_session / delete_session` | 生命周期 | 2 | `session-admin` |
| `fork_session(session_id, name?)` | 分支会话 | 2 | `fork` |
| `revert_session(session_id, checkpoint_id?)` | 回滚到检查点 | 2 | `revert` |
| `send_prompt(session_id, text, request_id, emit, attachments?, client_message_id?, options?)` | 发送并流式 | 1 | `chat` |
| `steer(session_id, text, request_id, client_message_id?)` | 运行中插话 | 2 | `steer` |
| `interrupt(session_id, run_id?)` | 中断 | 1 | `interrupt` |
| `answer_interaction(interaction_id, response)` | 审批/提问/表单统一应答 | 1 | `approval` / `questions` |
| `set_session_model / set_session_agent / set_session_mode` | 模型/代理/模式 | 1/2 | `models` / `agents` |
| `set_sandbox_policy / set_approval_policy` | 安全档位 | 2 | `sandbox` |
| `get_context_usage(session_id)` | 当前上下文占用 | 2 | `context` |
| `get_usage(session_id)` | token/费用统计 | 2 | `usage` |
| `read_subscription_quota()` | 订阅额度 | 2 | `subscription-quota` |
| `compact_session(session_id)` | 压缩上下文 | 2 | `compact` |
| `list_models / list_agents` | 模型/模式 | 1 | `models` / `agents` |
| `list_mcp_servers / list_mcp_tools / call_mcp_tool` | MCP | 2 | `mcp` |
| `list_skills / list_plugins` | 技能/插件 | 3 | `skills` / `plugins` |
| `get_config / update_config` | 配置读取/受控写入 | 3 | `config` |
| `get_auth_status / start_login / logout` | 登录状态；登录由官方 CLI 完成 | 2 | `auth` |
| `get_todo(session_id) / get_diff(session_id)` | 待办/差异 | 2 | `todos` / `diff` |
| `shutdown()` | 释放进程/连接 | 1 | — |

**默认实现**：所有 Tier 2/3 方法在基类返回 `{"supported": false}`，adapter 不实现也不会崩；`probe()` 的 capabilities 必须如实反映，不能“返回支持但调用失败”。

### 3.2 Canonical Event

所有 provider 事件统一成下面的 envelope：

```json
{
  "type": "message.delta",
  "provider": "codex",
  "sessionId": "codex:thr_...",
  "runId": "turn_...",
  "seq": 42,
  "ts": "2026-11-28T18:00:00.000Z",
  "payload": {},
  "rawType": "item/agentMessage/delta"
}
```

| Canonical type | 语义 | Codex 来源 | OpenCode 来源 | UI |
|---|---|---|---|---|
| `session.updated` | 标题/状态/模型变化 | `thread/name/updated`、`thread/status/changed` | `session.updated` | 会话头 |
| `turn.started` | 回合开始 | `turn/started` | `session.execution.started` | 状态条 |
| `message.delta` | 文本增量 | `item/agentMessage/delta` | `message.part.delta` / `session.text.delta` | 气泡流式 |
| `reasoning.delta` | 思考增量 | `item/reasoning/textDelta`、`summaryTextDelta` | `session.reasoning.delta` | 思考折叠 |
| `plan.updated` | 计划/todo | `turn/plan/updated`、`item/plan/delta` | `todo.updated` / `/todo` | 计划面板 |
| `tool.started` | 工具开始 | `item/started`（command/file/mcp） | `session.tool.started` | 工具卡 |
| `tool.updated` | 工具输出/进度 | `item/*/outputDelta`、`mcpToolCall/progress` | `session.tool.updated` | 工具卡 |
| `tool.completed` | 工具完成 | `item/completed` | `session.tool.completed` | 工具卡 |
| `diff.updated` | 文件差异 | `turn/diff/updated`、`fileChange/patchUpdated` | `session.diff.updated` / `/diff` | diff 面板 |
| `approval.requested` | 需要审批 | 3 个 `requestApproval` + legacy | `permission.asked` | 审批卡 |
| `approval.resolved` | 审批已解决 | `serverRequest/resolved` / 本地应答 | `permission.replied` | 关闭卡片 |
| `question.requested` | 需要回答 | `item/tool/requestUserInput` | `question.asked`（v1） / `form.created`（v2） | 表单 |
| `question.resolved` | 已回答/取消 | `serverRequest/resolved` | `question.replied/rejected` | 关闭表单 |
| `usage.updated` | token/费用 | `thread/tokenUsage/updated` | `message.updated` usage / `/context` | 用量条 |
| `context.updated` | 上下文占用 | `thread/tokenUsage/updated` | `/context` | 上下文环 |
| `compaction.started/completed` | 压缩 | `thread/compact/start` + item | `session.compaction.*` | 提示 |
| `turn.completed` | 完成 | `turn/completed` | `session.execution.succeeded` / `session.idle` | 结束态 |
| `turn.failed` | 失败 | `turn/completed(status=failed)` / `error` | `session.execution.failed` | 错误卡 |
| `turn.interrupted` | 中断 | `turn/completed(status=interrupted)` | `session.execution.interrupted` | 结束态 |
| `error` | 可重试/不可重试错误 | `error` | `session.error` | 错误条 |
| `warning` | 非致命告警 | `warning`、`configWarning` | `session.warning` | Toast |
| `status.changed` | provider/会话状态 | `thread/status/changed` | `session.status` | 状态点 |
| `checkpoint.created` | 检查点 | `thread/revert` 前快照 | `/revert/stage` | 回滚入口 |
| `mcp.status` | MCP 服务状态 | `mcpServer/startupStatus/updated` | `/mcp` 轮询 | MCP 面板 |
| `skills.changed` | 技能变化 | `skills/changed` | `/skill` 刷新 | 技能面板 |

### 3.3 Interaction 模型

```ts
type InteractionKind = "approval" | "question" | "elicitation" | "form";

interface InteractionRequest {
  id: string;                 // provider request id
  kind: InteractionKind;
  sessionId: string;
  runId?: string;
  title: string;
  body?: string;
  command?: string;           // 审批用
  cwd?: string;
  diff?: string;              // 文件审批用
  options: InteractionOption[];
  schema?: Record<string, unknown>; // question/elicitation
  scope: "turn" | "session" | "workspace";
  createdAt: string;
  expiresAt?: string;
  status: "pending" | "answered" | "cancelled" | "expired" | "unsupported";
}

interface InteractionOption {
  id: string;                 // accept / acceptForSession / decline / cancel
  label: string;
  style: "primary" | "danger" | "default";
  requiresMessage?: boolean;
}
```

**不变式：**

- 一个 provider request id 只能有一个 pending interaction。
- 应答必须幂等：重复应答返回 `already_resolved`，不报 500。
- turn 结束/中断/`serverRequest/resolved` 时，所有关联 pending 自动转 `cancelled`。
- UI 离开页面后，pending 仍可从 `GET /fleet/interactions?status=pending` 拉回。
- 未知阻塞请求：记录 `unsupported`，返回安全错误/拒绝，不让上游挂死。

### 3.4 Capability Registry

```ts
interface ProviderRuntime {
  provider: "codex" | "opencode";
  binaryPath: string;
  version: string;
  generation?: "1.x" | "2.x";   // OpenCode
  protocol?: string;             // codex app-server userAgent
  status: "ready" | "degraded" | "unavailable" | "auth_required";
  capabilities: Record<CapabilityKey, boolean>;
  auth?: { loggedIn: boolean; planType?: string; account?: string };
  lastProbeAt: string;
  probeLatencyMs: number;
  warnings: string[];
}
```

**Capability keys（首版）：**

`chat`、`steer`、`interrupt`、`history`、`resume`、`fork`、`revert`、`session-admin`、`approval`、`permission-profile`、`questions`、`forms`、`elicitation`、`plan`、`reasoning`、`diff`、`todos`、`context`、`usage`、`subscription-quota`、`compact`、`models`、`agents`、`mcp`、`skills`、`plugins`、`config`、`sandbox`、`auth`、`checkpoints`、`attachments`、`subagents`。

**规则：**

- `probe()` 返回的能力必须来自真实探测，不能只按版本号硬编码。
- 缓存 key = `(provider, binaryPath, version, generation, baseUrl)`；进程重启/升级即失效。
- 调用失败且错误是 `Unsupported` 时，自动把对应 capability 置 false 并 emit `warning`。
- UI 只展示 capability=true 的入口；false 的入口隐藏或禁用并给出原因。

---

## 4. 机制完整性矩阵（核心）

> 这张表回答“该有的机制是不是都有”。✅=已有且够用，🟡=有但不完整，⬜=未接，N/A=不适用。

| # | 机制 | 必须有的接口/行为 | Codex | OpenCode | 首版阶段 |
|---|---|---|---|---|---|
| 1 | 安装/版本/健康 | 二进制发现、`--version`、握手版本、健康检查、延迟 | 🟡 无版本门/无 init 超时 | 🟡 只按 `/api` 前缀 | P0 |
| 2 | 会话创建/列表 | 创建、游标分页、按 cwd 过滤、标题 | ✅ | ✅ | P0 |
| 3 | 会话恢复/分页 | `resume(excludeTurns)` + turns/items 分页；不重放全量 | 🟡 分页有，错误分类缺 | 🟡 v1/v2 历史未统一 | P0 |
| 4 | 会话管理 | rename/archive/unarchive/delete | ✅ | ✅ | P1 |
| 5 | 会话分支/回滚 | fork、revert、checkpoint、restore | ⬜ | 🟡 revert 未接全 | P2 |
| 6 | 发送/流式 | 文本、思考、工具、diff、完成 | ✅ | ✅ | P0 |
| 7 | 插话/排队 | steer、queue、运行中追加 | ⬜ | 🟡 只有 prompt | P1 |
| 8 | 中断/取消 | interrupt/abort、turn 级、清理 pending | ✅ | ✅ | P0 |
| 9 | 计划/推理/diff | plan delta、reasoning text、patchUpdated | 🟡 缺 3 类事件 | 🟡 plan/todo 不完整 | P1 |
| 10 | 工具调用 | command/file/MCP 的 start/update/complete | ✅ 核心 | ✅ 核心 | P1 补全 |
| 11 | 审批 | command/file/permissions/legacy；4 种决策；session grant | 🟡 通配错形状 | 🟡 v2 字段错 | P0 |
| 12 | 提问/表单/elicitation | requestUserInput、question、form、elicitation | ⬜ | 🟡 v1 缺 question | P0 |
| 13 | 模型/代理/模式 | 列表、切换、回读、variant 校验 | 🟡 只有 model/list | ✅ 基本 | P1 |
| 14 | 上下文/用量/压缩 | token usage、context、compact、compaction 事件 | ✅ 核心 | 🟡 context 未接 | P1 |
| 15 | 订阅额度 | quota 读取、窗口、重置时间、刷新通知 | ✅ 基本 | 🟡 experimental | P1 |
| 16 | 登录/账号 | auth status、login、logout、planType | 🟡 只有隐式 auth | ⬜ | P2 |
| 17 | MCP | server 列表、状态、tool 调用、resource、OAuth | ⬜ | 🟡 列表有 | P1 |
| 18 | 技能/插件 | 列表、启用/禁用、reload | ⬜ | ⬜ | P2 |
| 19 | 配置/沙箱 | config 读取、受控写入、permission profile | ⬜ | 🟡 config 有 | P2 |
| 20 | 重连/幂等 | 水位、快照对账、写不重放、pending 恢复 | 🟡 无水位 | 🟡 SSE 断流即失败 | P0/P1 |
| 21 | 错误/重试/遥测 | 错误分类、willRetry、指标、结构化日志 | 🟡 缺 error 通知 | 🟡 错误吞掉 | P0 |
| 22 | 多会话并发 | 每会话锁、单写者、跨客户端冲突提示 | ✅ 单进程 | ✅ | P1 |
| 23 | 安全/政策 | 不存 token、脱敏、workspace 边界、政策开关 | 🟡 | 🟡 | P0 |

---

## 5. Codex 通道规格

### 5.1 启动与传输

| 项 | 规格 |
|---|---|
| 命令 | `codex app-server --listen stdio://` |
| 传输 | stdio，JSONL，每行一个 JSON-RPC 2.0 消息（wire 上省略 `"jsonrpc":"2.0"`） |
| 工作目录 | 用户会话 cwd；必须通过 `allowedRoots` 校验 |
| 环境 | 继承用户环境；`CODEX_HOME` 不与其他实例共享（避免 WAL 分离损坏）；代理变量按需 |
| 进程 | 独立进程组；stderr 环形缓冲（最近 200 行）；关闭时 SIGTERM → 2s → SIGKILL |
| 健康 | `initialize` 成功 + `model/list` 成功；连续 3 次失败标记 unavailable |
| 并发 | 一个 app-server 进程可承载多个 thread；但**同一 thread 只允许一个写者** |

**initialize：**

```json
{
  "clientInfo": {"name": "studiolo", "title": "Studiolo", "version": "0.9.14"},
  "capabilities": {
    "experimentalApi": true,
    "optOutNotificationMethods": ["turn/diff/updated"],
    "requestAttestation": false,
    "mcpServerOpenaiFormElicitation": true,
    "requiredHumanApproval": false
  }
}
```

规则：

- 加 `Semaphore(1)`，并发 initialize 只发一次。
- 30s 超时；超时 kill 进程并标记 `init_timeout`，下次会话重新 spawn。
- 收到 `Already initialized` 当作成功。
- 成功后必须发 `initialized` 通知。
- 返回的 `userAgent` 解析版本，写入 `ProviderRuntime.protocol`。
- **不启用** `requestAttestation`（无设备证明需求）；`experimentalApi` 只在需要 experimental 方法时开启。

### 5.2 会话/thread 生命周期

| 操作 | 方法 | 关键参数 | 说明 |
|---|---|---|---|
| 新建 | `thread/start` | `model`、`modelProvider`、`cwd`、`approvalPolicy`、`approvalsReviewer`、`sandboxPolicy`、`baseInstructions`、`developerInstructions`、`config` | 返回 thread id、model、reasoningEffort、沙箱/审批状态 |
| 恢复 | `thread/resume` | `threadId`、`excludeTurns: true`、`initialTurnsPage` | 不重放全量；分页读 `thread/turns/list` |
| 列表 | `thread/list` | `cursor`、`limit`、`sortKey`、`modelProviders`、`sourceKinds`、`archived`、`searchTerm` | 避免跨账号/跨 provider 泄漏 |
| 读取 | `thread/read` | `threadId`、`includeTurns` | 单会话快照 |
| 历史 | `thread/turns/list` + `thread/items/list` | `cursor`、`limit`、`itemsView` | `summary` 用于列表，`full` 用于详情 |
| 重命名 | `thread/name/set` | `threadId`、`name` | — |
| 归档 | `thread/archive` / `thread/unarchive` | `threadId` | — |
| 删除 | `thread/delete` | `threadId` | 需二次确认 |
| 分支 | `thread/fork` | `threadId`、`name` | P2 |
| 回滚 | `thread/revert` | `threadId`、`checkpointId` | P2；配合 Studiolo git ref checkpoint |
| 压缩 | `thread/compact/start` | `threadId` | 长会话手动压缩 |

**错误分类（必须处理）：**

| 错误 | 处理 |
|---|---|
| `no rollout found` / thread not found | 回退到新建 thread，保留用户消息 |
| `modelProviderMismatch` | 提示“该会话由其他模型 provider 创建”，给“新建会话/切换 provider” |
| `already has an active writer` | 只读打开；提示“该会话在另一个 Codex 客户端运行” |
| `not loaded` | `thread/resume` 后再试一次，不无限重试 |
| `unsupported` / `-32601` | capability 置 false，UI 隐藏入口 |

### 5.3 Turn

**`turn/start` 参数：**

```json
{
  "threadId": "thr_...",
  "input": [{"type": "text", "text": "..."}],
  "cwd": "/path",
  "approvalPolicy": "on-request",
  "approvalsReviewer": "user",
  "sandboxPolicy": {"type": "workspace-write", "writableRoots": ["/path"], "networkAccess": false},
  "model": "gpt-5.1-codex",
  "effort": "medium",
  "summary": "auto",
  "clientUserMessageId": "uuid"
}
```

规则：

- `clientUserMessageId` 必须由 Studiolo 生成并在重连时回显，避免“用户消息重复”。
- 附件转成 `input` 的 image/localImage 项；不支持的附件类型要提前拒绝。
- `turn/steer` 用于运行中插话；它不接受 `additionalContext`，上下文要拼进 input 并单独记账。
- `turn/interrupt` 后等待 `turn/completed(status=interrupted)`；同时清理该 turn 的 pending interactions。
- 同一 thread 的 `turn/start` 必须串行；第二个请求返回 `thread_busy`，由 UI 提供“排队/中断后发送”。

### 5.4 事件处理

**必须处理（P0/P1）：**

| 通知 | 处理 |
|---|---|
| `item/started` | 建工具卡/消息卡；识别 `commandExecution`、`fileChange`、`mcpToolCall`、`reasoning`、`plan` |
| `item/agentMessage/delta` | 追加文本 |
| `item/reasoning/summaryTextDelta` + `summaryPartAdded` | 思考摘要 |
| `item/reasoning/textDelta` | 完整思考（若 UI 允许） |
| `item/plan/delta` | 计划增量 |
| `item/commandExecution/outputDelta` | 命令输出流 |
| `item/commandExecution/terminalInteraction` | 终端交互（P1） |
| `item/fileChange/outputDelta` | 文件变更输出（deprecated，保留兼容） |
| `item/fileChange/patchUpdated` | 实时 patch |
| `item/mcpToolCall/progress` | MCP 进度 |
| `item/completed` | 工具/消息定稿；带 `status`、`changes`、`usage` |
| `turn/plan/updated` | 计划快照（items 恒空，不要用它渲染步骤） |
| `turn/diff/updated` | 统一 diff（可 opt-out 自己算） |
| `turn/started` | 状态置 running |
| `turn/completed` | completed/failed/interrupted；清理 pending |
| `thread/tokenUsage/updated` | token/上下文 |
| `thread/status/changed` | active/idle/error |
| `thread/closed` | 关闭会话 |
| `serverRequest/resolved` | **P0**：关闭对应审批/提问卡 |
| `error` | **P0**：`willRetry`、`codexErrorInfo`；可重试时显示“重试中” |
| `warning` / `configWarning` / `deprecationNotice` | Toast/日志 |
| `account/rateLimits/updated` | 额度缓存失效 |
| `account/updated` | 登录/plan 变化 |
| `thread/compacted` | deprecated；改用 `contextCompaction` item |
| `mcpServer/startupStatus/updated` | MCP 状态 |
| `skills/changed` | 技能列表刷新 |

**可选/长尾（P2/P3）：** `thread/goal/*`、`thread/reverted`、`thread/name/updated`、`thread/archived/unarchived/deleted`、`thread/settings/updated`、`thread/queue/changed`、`thread/environment/*`、`model/rerouted`、`model/verification`、`autoApprovalReview/*`、`guardianWarning`、`hook/*`、`process/*`、`fs/changed`、`thread/realtime/*`（语音，不接）、`windowsSandbox/*`（平台专属）。

### 5.5 Server Request（审批/提问/工具）

**必须按精确 method 分派，不能子串通配。**

| # | method | params（关键字段） | 正确响应 | UI |
|---|---|---|---|---|
| 1 | `item/commandExecution/requestApproval` | `threadId`、`turnId`、`itemId`、`command`、`cwd`、`reason`、`proposedExecpolicyAmendment`、`availableDecisions` | `{"decision":"accept\|acceptForSession\|decline\|cancel"}` | 命令审批卡 |
| 2 | `item/fileChange/requestApproval` | `threadId`、`turnId`、`itemId`、`changes`、`reason`、`grantRoot` | `{"decision":"accept\|acceptForSession\|decline\|cancel"}` | diff 审批卡 |
| 3 | `item/permissions/requestApproval` | `threadId`、`turnId`、`itemId`、`permissions`、`reason` | `{"permissions": {...}, "scope":"turn\|session", "strictAutoReview"?: bool}` | 权限提升卡 |
| 4 | `item/tool/requestUserInput` | `threadId`、`turnId`、`itemId`、`questions[]`、`isBlocking` | `{"answers": {questionId: {"answers":["..."]}}}` | 问答表单 |
| 5 | `mcpServer/elicitation/request` | `threadId`、`serverName`、`message`、`requestedSchema` | `{"action":"accept\|decline\|cancel","content":{...}}` | 通用表单 |
| 6 | `item/tool/call` | `threadId`、`turnId`、`callId`、`tool`、`arguments` | `{"contentItems":[...],"success":true}` | 动态工具（若启用） |
| 7 | `applyPatchApproval` | `conversationId`、`callId`、`fileChanges`、`reason`、`grantRoot` | `{"decision":"approved" \| "approved_for_session" \| "abort" \| {"denied":{"rejection":"..."}}}` | 旧版补丁审批 |
| 8 | `execCommandApproval` | `conversationId`、`callId`、`command`、`cwd`、`reason` | `{"decision":"approved" \| "approved_for_session" \| "abort" \| {"denied":{"rejection":"..."}}}` | 旧版命令审批 |
| 9 | `account/chatgptAuthTokens/refresh` | `reason`、`previousAccountId` | `{"accessToken":"...","chatgptAccountId":"...","chatgptPlanType":"..."}` | 仅 SIWC 模式；本地模式不接 |
| 10 | `attestation/generate` | `challenge` | 设备证明 | 不接（无需求） |

**未知阻塞请求处理：**

```python
if method not in HANDLERS:
    if params.get("isBlocking", True):
        respond_error(req_id, -32601, f"Unsupported server request: {method}")
        emit_unsupported_interaction(method, params)
    else:
        # 非阻塞：记录并忽略
```

**legacy 注意：** `applyPatchApproval` / `execCommandApproval` 的决策枚举是 `approved/approved_for_session/denied/abort`，不能复用 v2 的 `accept/acceptForSession/decline/cancel`。

### 5.6 审批策略

**运行时模式（映射到三元组）：**

| Studiolo 模式 | approvalPolicy | approvalsReviewer | sandboxPolicy |
|---|---|---|---|
| 只读 | `on-request` | `user` | `read-only` |
| 自动 | `on-request` | `auto_review` | `workspace-write`（可配 network） |
| 完全访问 | `never` | `user` | `danger-full-access` |
| 自定义 | 用户选 | 用户选 | 用户选 |

规则：

- `never` 不是“自动批准”，而是“不询问”；危险操作仍受沙箱约束。UI 文案必须区分。
- `acceptForSession` 写入会话级规则；`accept` 只对本次。
- `permissions/requestApproval` 的 `scope` 决定 `turn`/`session`。
- 审批卡必须展示：命令/路径、cwd、原因、diff、网络目标、风险等级。
- 用户拒绝时回 `decline`；用户取消/关闭卡片回 `cancel`；不要用 `decline` 伪装取消。
- 审批结果要持久化到 interaction store，断线后可回看。

### 5.7 账号、额度、用量

| 能力 | 方法 | 说明 |
|---|---|---|
| 账号状态 | `account/read` | `requiresOpenaiAuth`、`account`、`planType` |
| 登录 | `account/login/start` | `type: chatgpt / apiKey`；返回 `authUrl`/`loginId`；**本地模式可用** |
| 取消登录 | `account/login/cancel` | — |
| 登出 | `account/logout` | — |
| 额度 | `account/rateLimits/read` | 同步阻塞；放后台线程 + 6s 超时 |
| 额度刷新 | `account/rateLimits/updated` | 通知；缓存失效 |
| 用量 | `account/usage/read` | token/费用；可选 |
| 信用 | `account/rateLimitResetCredit/consume` | 不自动调用 |

**政策开关：**

```yaml
codex:
  deployment: local | open_source | commercial | hosted
  auth_mode: app_server | siwc | api_key
```

- `local` / `open_source`：允许 app-server 订阅登录；用户各自登录。
- `commercial` / `hosted`：禁止 app-server 订阅认证；必须 SIWC 或 API key。
- 代码里禁止把 token 写入 Studiolo 数据库/日志；只保留 `account/read` 的 plan/账号显示名。

### 5.8 MCP / Skills / Config / Plugins

| 能力 | 方法 | 首版 |
|---|---|---|
| MCP 状态 | `mcpServerStatus/list` | P1 |
| MCP 工具 | `mcpServer/tool/call` | P1 |
| MCP 资源 | `mcpServer/resource/read` | P2 |
| MCP OAuth | `mcpServer/oauth/login` + 通知 | P2 |
| 技能列表 | `skills/list` | P2 |
| 技能配置 | `skills/config/write`、`skills/extraRoots/set` | P3 |
| 配置读取 | `config/read`、`configRequirements/read` | P2 |
| 配置写入 | `config/value/write`、`config/batchWrite` | P3（需用户确认） |
| MCP reload | `config/mcpServer/reload` | P2 |
| Permission profile | `permissionProfile/list` | P2 |
| 插件 | `plugin/list`、`plugin/install`、`plugin/uninstall` | P3 |
| Review | `review/start` | P2 |

### 5.9 版本与兼容

- **无 `protocolVersion`**：唯一可靠线索是 `initialize.userAgent` 和 `thread/start` 返回的 `cliVersion`。
- 启动时 `codex --version` 记录 semver；`initialize` 后以 `userAgent` 为准。
- 最低版本：`< 0.149` 视为 broken（T3 口径）；`>= 0.156` 支持；中间版本按“可用但警告”。
- 升级后 capability cache 失效；首次调用做一次轻量探测（`model/list` + `account/read`）。
- 生成 schema 做契约测试：`codex app-server generate-json-schema`，升级前 diff。
- 错误归一化：`-32601`、`unsupported app-server method`、`unknown variant`、`requires experimentalApi capability` 都映射为 `Unsupported`。

### 5.10 Codex 不接清单（明确理由）

| 组 | 不接理由 |
|---|---|
| `thread/realtime/*`（语音/音频） | 产品不做语音；事件量大 |
| `windowsSandbox/*` | Windows 专属；macOS 主路径不需要，Windows 版可后续 |
| `attestation/generate` | 无设备证明需求 |
| `feedback/*` | 无反馈上传入口 |
| `app/*`、`marketplace/*`、`plugin/share/*` | 应用/插件市场不在首版 |
| `externalAgentConfig/*` | 其他 agent 配置导入，非核心 |
| `threadSection/*` | Studiolo 自己管理会话分组 |
| `command/exec/*`、`fs/*`、`fuzzyFileSearch` | Studiolo 已有终端/文件面板/搜索，不重复造 |
| `account/gatewayOAuth/*` | 企业网关专属 |
| `account/securitySetup/read`、`workspaceMessages/read`、`sendAddCreditsNudgeEmail` | 账号运营，不影响编码 |
| `hooks/list`、`experimentalFeature/*` | 内部/实验特性，无 UI 需求 |

> 这些方法在 inventory 中标记为 `N/A` 或 `P3`；不影响“机制齐全”，因为它们是产品非目标，不是遗漏。

---

## 6. OpenCode 通道规格

### 6.1 启动与传输

| 项 | 规格 |
|---|---|
| 命令 | `opencode serve --hostname 127.0.0.1 --port 0`（托管）或连接用户已有 serve |
| 端口 | 托管模式用 `--port 0` 让系统分配；从 stdout/`service.json` 读实际地址 |
| 认证 | 1.x `OPENCODE_SERVER_PASSWORD`；2.x `OPENCODE_PASSWORD`；Basic username 固定 `opencode` |
| 生命周期 | 托管：SIGTERM → 5s → SIGKILL；空闲 30min 可回收；用户外部 serve 不主动关 |
| 健康 | `/global/health`（1.x）/ `/api/health`（2.x）+ 一次 `/api/model` 或 `/provider` |
| 并发 | 一个 serve 可承载多 session；同一 session 的 prompt 串行 |
| 发现 | 2.x 读 `~/.local/state/opencode/service.json`（XDG）；1.x 用端口探测 |

**托管 spawn 规则：**

- 不把密码写入命令行（进程列表可见）；用环境变量注入。
- stdout/stderr 环形缓冲；启动失败时把最后 50 行返回给 UI。
- 2.x `opencode serve` 端口默认可能为 0/随机；不要假设 4096。
- 不要复用用户不相关的 serve；必须校验 `/api/info`/`/global/health` 的 pid/url 与预期一致。

### 6.2 代际识别与能力表

**不能只判断 `/api` 是否存在**：1.19.6 也有 `/api`，但事件是 `session.next.*`；2.x 才是 `session.*`。

```
1. opencode --version → semver major
2. GET /api/info
   200 JSON + version → 2.x
   404 → 1.x
   200 HTML → 不是 OpenCode / 代理错误
3. GET /global/health → {healthy, version?}
4. 能力探测：
   GET /api/session/{id}/context → 2.x
   GET /session/status → 1.x
   GET /api/model → 两者都有
5. 缓存 key = (baseUrl, version, generation)
```

**能力表（首版）：**

| capability | 1.x | 2.x |
|---|---|---|
| `chat` | ✅ `/session/{id}/message` | ✅ `/api/session/{id}/prompt` |
| `steer` | 🟡 `prompt_async` + 队列 | 🟡 prompt delivery |
| `interrupt` | ✅ `/session/{id}/abort` | ✅ `/api/session/{id}/interrupt` |
| `resume` | ✅ history | ✅ `/history?after` |
| `fork` | ✅ `/session/{id}/fork` | 🟡 无直接 fork，需复制 |
| `revert` | ✅ `/revert`/`/unrevert` | ✅ `/revert/stage`、`/revert/commit`、`/revert/clear` |
| `questions` | ✅ `/question` | ✅ `/api/session/{id}/question`（1.19 experimental） |
| `forms` | ❌（用 question） | ✅ `/api/session/{id}/form`（2.x） |
| `permissions` | ✅ `{reply}` | ✅ `{reply}` + saved rules |
| `context` | 🟡 从 message usage 推 | ✅ `/context` |
| `compact` | ✅ `/summarize` | ✅ `/compact` |
| `mcp` | ✅ `/mcp` | ✅ `/api/mcp` |
| `skills` | ✅ `/skill` | ✅ `/api/skill` |
| `todos` | ✅ `/session/{id}/todo` | ✅ `/api/session/{id}/todo` |
| `diff` | ✅ `/session/{id}/diff` | ✅ `/api/session/{id}/diff` |
| `subscription-quota` | 🟡 `/api/experimental/usage/limits` | 🟡 同上 |

### 6.3 会话生命周期

| 操作 | 1.x | 2.x |
|---|---|---|
| 创建 | `POST /session` `{parentID?, title?}` | `POST /api/session` |
| 列表 | `GET /session` | `GET /api/session` |
| 读取 | `GET /session/{id}` | `GET /api/session/{id}` |
| 重命名 | `PATCH /session/{id}` `{title}` | `PATCH /api/session/{id}` |
| 删除 | `DELETE /session/{id}` | `DELETE /api/session/{id}` |
| 分支 | `POST /session/{id}/fork` | 无直接；复制消息到新 session（P2） |
| 中断 | `POST /session/{id}/abort` | `POST /api/session/{id}/interrupt` |
| 摘要 | `POST /session/{id}/summarize` | `POST /api/session/{id}/compact` |
| 回滚 | `POST /session/{id}/revert` + `/unrevert` | `POST /api/session/{id}/revert/stage`、`/revert/commit`、`/revert/clear` |
| 子会话 | `GET /session/{id}/children` | `GET /api/session/{id}/children` |
| 状态 | `GET /session/status` | `GET /api/session/active`（部分） |

**注意：**

- v2 `PATCH/DELETE` 对不存在的 session 可能返回 **200 text/html**（SPA 兜底）；必须校验 JSON。
- 删除/重命名前先 `GET` 确认归属；不要跨 workspace。
- 恢复历史：不要只依赖 SSE；先 `GET message`/`history`，再用 `after` 水位接增量。

### 6.4 Prompt / Turn

| | 1.x | 2.x |
|---|---|---|
| 发送 | `POST /session/{id}/message`，body `{parts:[{type:"text",text}], model?, agent?}` | `POST /api/session/{id}/prompt`，body `{prompt:[...], delivery?}` |
| 异步 | `POST /session/{id}/prompt_async` | `POST /api/session/{id}/prompt` + `delivery` |
| 模型 | `POST /session/{id}/model` 或 body `model` | `POST /api/session/{id}/model` |
| 代理 | `POST /session/{id}/agent` | `POST /api/session/{id}/agent` |
| 命令 | `POST /session/{id}/command` | 无直接 |
| Shell | `POST /session/{id}/shell` | 无直接 |

规则：

- **先 switch model/agent，再 prompt**；不要假设 prompt body 一定接受 model。
- model variant（如 `high`/`max`）必须先用 `/api/model` 的 variants 校验；非法 variant 会被静默忽略或 400。
- 同一 session 的 prompt 串行；并发时返回 `session_busy`。
- v2 `prompt` 的 `delivery` 决定 queue/steer；如果用户选择“插话”，用 delivery 语义，不要中断重发。
- 发送成功后保存 `clientMessageId`（Studiolo 生成）并在历史里去重。

### 6.5 事件与 SSE

| | 1.x | 2.x |
|---|---|---|
| 全局流 | `GET /event`（SSE） | `GET /api/event`（volatile，无重放） |
| 会话流 | 无 | `GET /api/session/{id}/event?after=seq` |
| 历史对账 | `GET /session/{id}/message` | `GET /api/session/{id}/history?after=seq` |
| 事件名 | `message.part.delta`、`message.part.updated`、`session.idle`、`permission.asked`、`question.asked` | `session.text.delta`、`session.reasoning.delta`、`session.tool.*`、`session.execution.*`、`permission.asked`、`form.created` |
| 1.x experimental `/api/event` | `session.next.*` | — |

**SSE 规则：**

- 连接后先建立 subscriber，再读历史；避免“读历史期间的新事件”丢失。
- 心跳/静默 45s 判定断流；重连退避 1s/2s/5s/10s，最大 30s。
- 每个事件带 `seq`（或本地单调计数）；前端用 `lastSeq` 去重/补洞。
- 2.x 全局 `/api/event` 明确 volatile：断线后必须用 per-session event/history 对账，不能假设补发。
- 事件 decode 失败：
  - 如果 envelope 是 `session.execution.succeeded/failed/interrupted` 但 payload 不可读 → 合成 `turn.failed`/`turn.completed`，结束 turn。
  - 其他不可读事件 → 计数 + warning，不阻塞。
- 收到 `session.idle`（1.x）或 `session.execution.*`（2.x）都要结束 turn；不能只认一种。

### 6.6 权限

**请求事件：**

```json
{
  "type": "permission.asked",
  "properties": {
    "id": "per_...",
    "sessionID": "ses_...",
    "permission": "bash",
    "patterns": ["rm -rf build"],
    "metadata": {"command": "rm -rf build", "cwd": "/path"},
    "always": ["bash:rm -rf build"]
  }
}
```

**应答：**

| 版本 | 端点 | body |
|---|---|---|
| 1.x | `POST /permission/{id}/reply` | `{"reply":"once\|always\|reject"}` |
| 2.x | `POST /api/session/{id}/permission/{id}/reply` | `{"reply":"once\|always\|reject","message?":"..."}` |

规则：

- **字段是 `reply`，不是 `decision`**；2.x OpenAPI `required: ["reply"]`。
- `once` = 本次；`always` = 写入 saved permission（若支持）；`reject` = 拒绝。
- 404 `PermissionNotFoundError` = 已解决/过期；关闭卡片并 refetch，不重试。
- 1.x 的 `always` 数组是“建议的持久规则”，不要无条件写全局；让用户确认。
- 审批卡展示：`permission` 类型、`patterns`、命令、cwd、风险。
- 1.x 没有 `saved` 端点；2.x 有 `/api/permission/saved`，可列出/删除。

### 6.7 提问 / 表单

**1.x `question.asked`：**

```json
{
  "type": "question.asked",
  "properties": {
    "id": "que_...",
    "sessionID": "ses_...",
    "questions": [
      {"header":"选择方案","question":"用哪个？","options":[{"label":"A","description":"..."}],"multiple":false}
    ]
  }
}
```

应答：`POST /question/{id}/reply` body `{"answers":[["A"]]}`；拒绝：`POST /question/{id}/reject`。

**2.x form：**

- 事件 `form.created`，可能带 `sessionID: "global"`；按 `form.id` 处理，不要按 session 过滤掉。
- 应答：`POST /api/session/{sessionID}/form/{formID}/reply` body `{"answer": ...}`；取消用 reject/close（按 OpenAPI）。
- 1.19.6 的 `/api` 实际是 `question` 端点，不是 `form`；只有 2.x 才用 form。**版本探测必须正确**。

**统一：**

- 一个 UI 组件渲染 question/form/elicitation；按 `kind` 切换。
- 表单有超时/关闭；关闭时回 reject/cancel，不要让上游挂住。
- 用户答案要持久化，断线后能回看。

### 6.8 上下文 / 用量 / 压缩 / 额度

| 能力 | 端点 | 说明 |
|---|---|---|
| 上下文 | `GET /api/session/{id}/context`（2.x） | 优先；返回 token 上限/占用 |
| 上下文（1.x） | 最后一条 assistant message 的 `tokens` | 兜底；不是精确占用 |
| 用量 | message/assistant `tokens` | `input`/`output`/`reasoning`/`cache` |
| 压缩 | `POST /api/session/{id}/compact`（2.x）/ `/summarize`（1.x） | 事件 `session.compaction.*` |
| 额度 | `GET /api/experimental/usage/limits` | 404/HTML/503 分别处理 |

**额度语义：**

- 404 / 200 text/html → `unsupported`，不显示面板。
- 503 → `unavailable`，显示“稍后重试”，不要缓存为 0。
- 200 JSON 但字段缺失 → `unknown`，显示原始窗口信息，不计算百分比。
- 额度缓存 60s；`account/rateLimits/updated` 类似通知（Codex）到来时失效。
- 不要调用未文档化的计费端点。

### 6.9 MCP / Skills / Agents / Config

| 能力 | 1.x | 2.x |
|---|---|---|
| MCP 列表/连接 | `GET/POST /mcp`、`/mcp/{name}/connect` | `GET /api/mcp` |
| MCP OAuth | `/mcp/{name}/auth/*` | `/api/mcp/{name}/auth/*`（按版本） |
| Skills | `GET /skill` | `GET /api/skill` |
| Agents | `GET /agent` | `GET /api/agent` |
| Commands | `GET /command` | `GET /api/command` |
| Config | `GET/PATCH /config`、`/global/config` | 同 |
| Providers | `GET /provider`、`/config/providers` | `GET /api/provider`、`/api/model` |

规则：

- MCP 连接/断开是写操作，必须用户点击；不要自动重连。
- Skill/agent 列表只读；启用/禁用若没有官方端点，不做本地假开关。
- Config 写入只允许白名单键；写前备份，写后回读。

### 6.10 认证

- 1.x server password：`OPENCODE_SERVER_PASSWORD`；2.x：`OPENCODE_PASSWORD`。
- Basic username 固定 `opencode`；不要用空密码绕过。
- Provider OAuth：`POST /provider/{id}/oauth/authorize` + `callback`；登录态留在 OpenCode 自己的凭据库，Studiolo 不存 token。
- 认证失败：`401` → `auth_required`；不要重试到死。

### 6.11 版本与兼容

- 1.x 与 2.x 并行发版；不要用“最新版”假设。
- `/api` 是 experimental 的版本化面，不是“2.x 专属”；必须用 `/api/info` 和事件前缀双重确认。
- 2.x `session.idle` 可能不发出；完成判据用 `session.execution.*`。
- 未知路由 200 text/html：所有写操作都要 `content-type` 守卫。
- `503 ServiceUnavailableError` 表示 server 正在启动/重启；首次 prompt 可短退避重试（读操作），写操作要先确认是否已执行。
- 版本矩阵测试：1.19.6 + 2.x 最新稳定版各一套。

### 6.12 OpenCode 不接清单（明确理由）

| 组 | 不接理由 |
|---|---|
| `/tui/*` | Studiolo 是 GUI，不是 TUI |
| `/pty/*`、`/api/pty/*` | Studiolo 自带终端 |
| `/api/fs/*`、`/file*`、`/find*`、`/lsp`、`/formatter` | Studiolo 自带文件/搜索/LSP 面板 |
| `/global/upgrade`、`/global/dispose`、`/instance/dispose` | 升级/销毁由 Studiolo 生命周期管理 |
| `/sync/*` | OpenCode 内部同步协议，非第三方契约 |
| `/experimental/workspace*`、`/experimental/worktree*` | Studiolo 自己管理 worktree |
| `/experimental/console*`、`/experimental/control-plane/*`、`/experimental/project/*`、`/experimental/resource` | 内部/控制面实验特性 |
| `/api/integration*`、`/api/credential*`、`/api/location`、`/api/reference` | 与编码会话无关 |
| `/api/command`、`/command` | Studiolo 自己的命令面板 |
| `/log` | 客户端日志，不走 server |
| `/vcs/*`、`/project/*` | Studiolo 自带 git/worktree；diff 用 session diff |

> 这些在 inventory 中标记 `N/A`；其余端点全部有明确阶段，不留“未知”。

---

## 7. Studiolo 产品层

### 7.1 Backend schema

| 模型 | 字段 | 说明 |
|---|---|---|
| `ProviderRuntime` | provider、version、generation、status、capabilities、auth、lastProbeAt、warnings | `/fleet/providers` 返回 |
| `SessionMeta` | id、provider、upstreamId、cwd、title、model、agent、mode、status、createdAt、lastTurnAt、watermark | 会话列表/详情 |
| `Interaction` | id、kind、sessionId、runId、title、body、command、cwd、diff、options、schema、scope、status、createdAt、expiresAt | 审批/提问统一 |
| `UsageSnapshot` | input、output、reasoning、cacheRead、cacheWrite、contextUsed、contextLimit、source | 用量/上下文 |
| `QuotaSnapshot` | provider、windows[]、credits、planType、status、fetchedAt | 额度面板 |
| `CapabilityCache` | key、capabilities、version、updatedAt | 探测缓存 |
| `ApprovalRule` | provider、action、resource、effect、scope、createdAt | 会话级/持久授权 |

### 7.2 Backend routes

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/fleet/providers` | provider 列表 + runtime/capabilities |
| GET | `/fleet/providers/{provider}/models` | 模型/effort/variant |
| GET | `/fleet/providers/{provider}/agents` | agent/mode |
| GET | `/fleet/providers/{provider}/mcp` | MCP 状态 |
| GET | `/fleet/providers/{provider}/skills` | 技能 |
| GET | `/fleet/providers/{provider}/quota` | 额度 |
| GET | `/fleet/providers/{provider}/auth` | 登录状态 |
| POST | `/fleet/providers/{provider}/auth/login` | 启动官方登录流程（返回 URL/状态） |
| POST | `/fleet/providers/{provider}/auth/logout` | 登出 |
| POST | `/fleet/sessions` | 新建会话 |
| GET | `/fleet/sessions` | 列表（cursor） |
| GET | `/fleet/sessions/{id}` | 详情/状态 |
| GET | `/fleet/sessions/{id}/history` | 历史（cursor） |
| POST | `/fleet/sessions/{id}/prompt` | 发送 |
| POST | `/fleet/sessions/{id}/steer` | 插话 |
| POST | `/fleet/sessions/{id}/interrupt` | 中断 |
| PATCH | `/fleet/sessions/{id}` | 重命名 |
| POST | `/fleet/sessions/{id}/archive` | 归档 |
| DELETE | `/fleet/sessions/{id}` | 删除 |
| POST | `/fleet/sessions/{id}/fork` | 分支 |
| POST | `/fleet/sessions/{id}/revert` | 回滚 |
| POST | `/fleet/sessions/{id}/compact` | 压缩 |
| GET | `/fleet/sessions/{id}/context` | 上下文 |
| GET | `/fleet/sessions/{id}/todo` | 待办 |
| GET | `/fleet/sessions/{id}/diff` | 差异 |
| GET | `/fleet/interactions` | pending/历史 |
| POST | `/fleet/interactions/{id}/respond` | 审批/问答/表单统一应答 |
| WS | `/fleet/events` | canonical events + seq |

**兼容原则：** 现有 `/fleet/...` 路由能复用的复用；新路由按 provider 泛化，不再写 `Literal["codex","opencode"]` 的白名单。

### 7.3 前端 surface

| Surface | 内容 | 关键交互 |
|---|---|---|
| Provider 卡 | 版本、状态、auth、capability 摘要、延迟 | 重新探测、登录 |
| 模型/模式选择 | model、effort、agent、sandbox、approval mode | capability=false 时禁用并给原因 |
| 消息流 | 文本、思考、工具卡、计划、diff、错误 | 流式、折叠、重试 |
| Interaction Center | 审批、提问、表单、elicitation | 允许一次/会话/拒绝/取消；持久；超时 |
| 会话菜单 | 重命名、归档、删除、fork、revert、compact | 二次确认 |
| 用量/额度 | token、上下文环、5h/周窗口、reset | 刷新、过期提示 |
| MCP/Skills | server 状态、工具、技能 | 连接/断开（仅官方端点） |
| 错误/重连 | willRetry、断流、版本不支持 | 重连、查看日志 |

### 7.4 前端不变式

1. pending interaction 数量在会话列表/标题上有 badge；切走再回来还在。
2. 审批/提问未解决时，输入框可以继续输入，但发送要提示“有未处理的请求”；可以选择排队。
3. 每个 interaction 都有“取消/关闭”，关闭必须回 `cancel/reject`，不能只隐藏 UI。
4. `clientMessageId` 用于去重：重连/重发不会出现两条用户消息。
5. 工具卡状态只能从 `running → completed/failed`，不允许回退；重复事件按 id 合并。
6. 任何“成功”都必须有 JSON body 或明确的 204；HTML 200 一律按失败处理。
7. 错误条必须区分：可重试（willRetry）、需要用户操作（auth/approval）、不可恢复（版本不支持/崩溃）。

### 7.5 持久化

| 表 | 内容 | 保留 |
|---|---|---|
| `provider_runtime` | 最近探测结果/版本/能力 | 覆盖 |
| `session_map` | Studiolo id ↔ provider id、cwd、watermark | 永久 |
| `interaction` | 请求/响应/状态/时间 | 30 天 |
| `event_cursor` | session 级 lastSeq | 覆盖 |
| `capability_cache` | 版本/能力/时间 | 覆盖 |
| `approval_rule` | 会话级/持久授权 | 用户可删 |

**禁止**：token、auth.json 内容、密码、完整环境变量。

---

## 8. 实施阶段

### Phase 0：契约与探针（0.5–1 天）

| 任务 | 交付 | 验收 |
|---|---|---|
| 固化 Codex schema 快照 | `tests/fixtures/codex/schema-0.171.0/` | `generate-json-schema` 可重复生成，diff 为空 |
| 固化 OpenCode OpenAPI 快照 | `tests/fixtures/opencode/openapi-1.19.6.json` | `/doc` 抓取可重复，路径数 162 |
| CapabilityRegistry 骨架 | `capabilities.py` | 单测覆盖版本解析/缓存失效/未知方法降级 |
| 录制 fixture 工具 | `scripts/record_codex.py`、`scripts/record_opencode.py` | 能录一段真实 turn + 审批 |

### Phase 1：P0 正确性（2–3 天）

| 任务 | 交付 | 验收 |
|---|---|---|
| Codex server request 路由表 | `codex_server_requests.py` | 10 个 method 的响应形状单测；未知阻塞请求返回 -32601 且不挂 |
| Codex `serverRequest/resolved` + `error` | event normalizer | turn 结束/中断后 pending 清零；willRetry 可见 |
| OpenCode `reply` 字段 + 描述字段 | `opencode.py` | 2.x 审批 204；1.x/2.x 描述正确 |
| OpenCode 代际探测 | `opencode_probe.py` | 1.19.6 判 1.x；2.x 判 2.x；HTML 200 判失败 |
| OpenCode v1 question | `opencode.py` | question.asked 出现表单；reply/reject 生效 |
| 写操作 JSON 守卫 | `http_guard.py` | rename/delete/usage 对 HTML 200 返回 unsupported |
| Interaction store | `interactions.py` | pending 可拉回；重复应答幂等 |

### Phase 2：核心对等（4–5 天）

| 任务 | 交付 | 验收 |
|---|---|---|
| Codex steer | `turn/steer` | 运行中插话，不新建 turn |
| Codex plan/reasoning/patch 事件 | normalizer | 计划/思考/实时 diff 可见 |
| Codex thread/status、turn/started | normalizer | 状态点/运行态准确 |
| Codex 模型/审批三元组 | `thread/start`/`turn/start` | 只读/自动/完全访问三档可切 |
| OpenCode context/history/todo/diff | adapter | 2.x 全有；1.x 兜底 |
| OpenCode per-session SSE + watermark | `opencode_sse.py` | 断流后对账不丢消息 |
| 模型/agent/variant 校验 | adapter | 非法 variant 不静默 |
| 会话管理 | rename/archive/delete/fork | 二次确认；HTML guard |

### Phase 3：扩展能力（5–7 天）

| 任务 | 交付 | 验收 |
|---|---|---|
| Codex fork/revert/checkpoint | adapter + git ref | fork 可独立继续；revert 可恢复 |
| Codex MCP/skills/config | adapter + UI | 列表/状态/调用；写配置需确认 |
| Codex account/login/quota | adapter + UI | 本地登录；plan/额度显示 |
| OpenCode MCP/skills/agents/config | adapter + UI | 列表/连接；只读开关 |
| OpenCode revert/fork/summarize | adapter | 1.x/2.x 语义正确 |
| OpenCode 2.x managed service | launcher | 端口/密码/回收 |
| 额度面板统一 | QuotaSnapshot | 1.x/2.x/Codex 统一渲染 |

### Phase 4：加固（3–5 天）

| 任务 | 交付 | 验收 |
|---|---|---|
| chaos 测试 | `tests/chaos/` | kill/断网/503/HTML 200/slow init 全过 |
| 指标/日志/脱敏 | metrics + logs | 无 token；关键路径有耗时 |
| 文档/政策开关 | README + config | local/commercial 模式可配 |
| E2E 矩阵 | Playwright/daemon 测试 | 两 provider × 核心场景 |

**总估时：3–4 周（单人，含测试）。**

---

## 9. 测试与验收

### 9.1 Codex 契约测试

| 用例 | 断言 |
|---|---|
| schema 快照 | 升级前后 diff 可审；新增/删除 method 显式记录 |
| server request 矩阵 | 10 个 method 的响应 JSON 形状正确；legacy 枚举正确 |
| 未知阻塞请求 | 返回 JSON-RPC error；UI 出现 unsupported interaction；不挂 |
| `serverRequest/resolved` | 对应 pending 转 cancelled |
| `error willRetry` | UI 显示重试；不重复用户消息 |
| resume 分页 | 长会话只加载第一页；翻页无重复 |
| provider mismatch | 给出可操作提示，不无限重试 |
| slow init | 30s 后 kill；下次会话可恢复 |
| process kill | turn 失败可见；pending 清理 |

### 9.2 OpenCode 契约测试

| 用例 | 断言 |
|---|---|
| OpenAPI 快照 | 1.19.6 162 paths；2.x 快照单独存 |
| 代际探测 | `/api/info` 404 → 1.x；200 → 2.x；HTML → unavailable |
| 权限应答 | body 必须是 `reply`，不是 `decision`；1.x/2.x 各自端点 |
| 权限描述 | 1.x 用 `permission+patterns`；2.x 用 `action+resources` |
| question/form | 1.x question 表单；2.x form（含 global sessionID） |
| HTML 200 | rename/delete/usage 不静默成功 |
| SSE 断流 | 45s 判死；重连后 history 对账 |
| 不可解码结束 | 合成 turn 结束，不永久 running |
| 503 | 读操作退避；写操作不重放 |
| 额度 | 404/HTML/503/null 分别正确 |

### 9.3 E2E

每个 provider 跑一遍：

1. 新建会话 → 发消息 → 流式文本。
2. 触发命令 → 审批卡 → 接受 → 工具完成。
3. 触发文件修改 → diff → 审批 → 应用。
4. 触发提问 → 回答 → 继续。
5. 中断 → 状态 interrupted。
6. 重连 → 历史一致，pending 还在。
7. 切换模型 → 回读一致。
8. 压缩 → 上下文下降。
9. 额度 → 显示/刷新。
10. 删除/归档/重命名。

### 9.4 安全测试

- 日志/DB 无 token、密码、auth.json。
- 错误信息不回显敏感环境变量。
- 审批卡对危险命令（`rm -rf`、`curl | sh`）高亮。
- workspace 边界：cwd 不在 allowedRoots 直接拒绝。
- 政策开关：`commercial` 模式下 app-server 订阅认证被禁用。

---

## 10. 政策、风险与部署

### 10.1 Codex

| 部署 | 允许的认证 | 说明 |
|---|---|---|
| 本地自用 | app-server（ChatGPT 订阅） | 官方允许 local application |
| 开源分发 | app-server（用户各自登录） | 官方允许 open-source application |
| 商业/托管 | **SIWC / API key** | app-server 订阅认证从未允许 |

**硬规则：**

- 不共享账号、不共享 token、不做多账号轮换。
- 不把 auth.json 复制到 Studiolo 自己的存储。
- 不绕过 rate limit；额度只读。
- 商业/托管模式必须在启动时检查 `deployment` 配置，禁止 app-server auth。

### 10.2 OpenCode

- MIT 开源；`opencode serve` 是官方第三方接入面。
- `/api/*` 是 experimental 面，允许变更；必须做版本/内容守卫。
- Go/Zen 额度是 OpenCode 自己的订阅；只读官方端点。
- 不调用未文档化的计费/控制面端点。

### 10.3 风险表

| 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|
| Codex 协议无版本号，升级破坏 | 高 | 中 | schema 快照 + capability 探测 + 版本门 |
| OpenCode 1.x/2.x 误判 | 高 | 高 | `/api/info` + 事件前缀 + 双版本 fixture |
| 审批形状错导致挂死 | 中 | 高 | 精确 method 路由 + 未知请求安全错误 |
| SSE 断流丢事件 | 中 | 中 | 水位 + history 对账 + 不可解码收尾 |
| HTML 200 假成功 | 高 | 中 | 所有写操作 content-type 守卫 |
| 政策误用（商业/托管） | 低 | 高 | deployment 开关 + 启动检查 |
| 凭据泄漏 | 低 | 高 | 不存 token + 日志脱敏 + 审批 |

---

## 11. Definition of Done

一个 provider 算“接完”，必须同时满足：

- [ ] `probe()` 返回真实版本/认证/能力，UI 可见。
- [ ] 新建/恢复/分页/重命名/归档/删除全通。
- [ ] 文本/思考/计划/工具/diff/用量/状态/错误/完成事件全通。
- [ ] 审批、提问、表单、elicitation 都有请求/应答/取消/超时/持久。
- [ ] 中断/steer（若支持）可用，pending 正确清理。
- [ ] 断线重连后历史一致、pending 还在、不重复消息。
- [ ] 模型/agent/模式切换可回读。
- [ ] 上下文/压缩/额度按能力显示。
- [ ] 版本不支持时有明确降级，不静默失败。
- [ ] 契约测试、E2E、chaos、安全测试全绿。
- [ ] 政策开关与文档就位。

---

## 附录

- **A. Codex 全量接口清单**：见 `docs/inventory-codex-opencode-native.md` 第 1 章（110 ClientRequest / 10 ServerRequest / 87 ServerNotification，逐项状态与阶段）。
- **B. OpenCode 全量接口清单**：见同文档第 2 章（162 端点，按组状态与阶段）。
- **C. 实施勾选清单**：见 `docs/checklist-codex-opencode-native.md`。
- **D. 调研底稿**：`~/Projects/refs/studiolo-codex-opencode-native-analysis.md`。

