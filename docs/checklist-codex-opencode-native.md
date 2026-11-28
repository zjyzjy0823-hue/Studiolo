# Codex / OpenCode 原生通道实施清单

> 用法：按 Phase 顺序勾选；每个条目都必须有对应测试或可复现验收，不能“代码写完就算”。
> 规格：`docs/spec-codex-opencode-native.md`；接口清单：`docs/inventory-codex-opencode-native.md`。

---

## Phase 0：契约与探针（0.5–1 天）

### 0.1 快照

- [ ] Codex schema 快照落盘：`codex app-server generate-json-schema --out tests/fixtures/codex/schema-0.171.0`
- [ ] 校验 schema 文件数 331、ClientRequest 110、ServerRequest 10、ServerNotification 87
- [ ] OpenCode OpenAPI 快照落盘：`GET /doc` → `tests/fixtures/opencode/openapi-1.19.6.json`
- [ ] 校验 path 数 162
- [ ] 快照脚本可重复执行，diff 为空

### 0.2 探针

- [ ] `ProviderRuntime` 数据结构（provider/version/generation/status/capabilities/auth/latency/warnings）
- [ ] `CapabilityRegistry` 骨架：版本解析、缓存 key、失效规则
- [ ] Codex 探针：`codex --version` + `initialize.userAgent` + `model/list`
- [ ] OpenCode 探针：`opencode --version` + `/api/info`（2.x）/`/global/health`（1.x）+ `/api/model`
- [ ] 未知方法/端点降级为 `Unsupported`，不抛 500
- [ ] 探针单测：安装/未安装/旧版本/新版/HTML 200/超时

### 0.3 录制

- [ ] `scripts/record_codex.py`：录制一段真实 turn + 审批 + 错误
- [ ] `scripts/record_opencode.py`：录制 1.x 与 2.x 的 SSE（或假 server）
- [ ] fixture 脱敏：无 token、无用户名、无绝对家目录

---

## Phase 1：P0 正确性（2–3 天）

### 1.1 Codex Server Request

- [ ] 新建 `codex_server_requests.py`，按精确 method 分派，删除 `"requestApproval" in method` 通配
- [ ] `item/commandExecution/requestApproval` → `{decision: accept|acceptForSession|decline|cancel}`
- [ ] `item/fileChange/requestApproval` → 同上
- [ ] `item/permissions/requestApproval` → `{permissions: {...}, scope: turn|session}`
- [ ] `item/tool/requestUserInput` → `{answers: {questionId: {answers: [...]}}}`
- [ ] `mcpServer/elicitation/request` → `{action: accept|decline|cancel, content: {...}}`
- [ ] `item/tool/call` → `{contentItems: [...], success: bool}`（未启用时返回安全错误）
- [ ] `applyPatchApproval` / `execCommandApproval` → legacy 枚举 `approved/approved_for_session/denied/abort`
- [ ] 未知阻塞请求 → JSON-RPC error `-32601` + unsupported interaction；不挂起
- [ ] 未知非阻塞请求 → 记录 warning，不回复
- [ ] 单测覆盖 10 个 method 的响应形状 + 未知请求

### 1.2 Codex 状态与错误

- [ ] 处理 `serverRequest/resolved`：关闭对应 pending；turn 结束/中断时兜底清理
- [ ] 处理 `error`：`willRetry` 显示“重试中”；`codexErrorInfo` 分类
- [ ] 处理 `turn/started`：状态置 running
- [ ] 处理 `thread/status/changed`：active/idle/error
- [ ] `turn/completed` 的 failed/interrupted 都能落状态
- [ ] 测试：turn 失败后无 pending；重连后状态一致

### 1.3 OpenCode 权限

- [ ] v2 应答字段改为 `{"reply": ...}`，删除 `{"decision": ...}`
- [ ] v1 应答 `POST /permission/{id}/reply` body `{"reply": "once|always|reject"}`
- [ ] v2 应答 `POST /api/session/{id}/permission/{id}/reply` body `{"reply": ...}`
- [ ] 权限描述：v1 用 `permission` + `patterns`；v2 用 `action` + `resources`
- [ ] 404 `PermissionNotFoundError` → 关闭卡片 + refetch，不重试
- [ ] 单测：1.x / 2.x 各自 body 断言；description 断言

### 1.4 OpenCode 代际与守卫

- [ ] `opencode_probe.py`：`/api/info` 200 JSON → 2.x；404 → 1.x；HTML → unavailable
- [ ] 1.19.6 实际判定为 1.x（不是“有 /api 就是 2.x”）
- [ ] 写操作统一 `content-type: application/json` 守卫；HTML 200 → `unsupported`
- [ ] rename/delete/usage/form 的假成功用例
- [ ] 503 `ServiceUnavailableError`：读操作退避；写操作不盲目重放

### 1.5 OpenCode 提问

- [ ] 处理 `question.asked`（1.x）→ `question.requested`
- [ ] `POST /question/{id}/reply` body `{"answers": [[label]]}`
- [ ] `POST /question/{id}/reject` 处理取消
- [ ] 处理 `form.created`（2.x，含 `sessionID: "global"`）→ `question.requested` / `form.requested`
- [ ] 2.x form 应答走 `/api/session/{id}/form/{id}/reply`
- [ ] `reply_form` 在 v1 不再伪成功；不支持时返回 `unsupported`
- [ ] 单测：v1 question / v2 form / global sessionID

### 1.6 Interaction Store

- [ ] pending 持久化：`GET /fleet/interactions?status=pending` 可拉回
- [ ] 应答幂等：重复应答返回 `already_resolved`，不 500
- [ ] 关闭/超时：转 `cancelled/expired`，并回上游 cancel/reject
- [ ] 切页面/重连后 badge 数量正确
- [ ] 单测：重复应答、过期、并发应答

### 1.7 事件收尾

- [ ] OpenCode SSE 不可解码的 `session.execution.*` → 合成 turn 结束
- [ ] Codex JSONL 解析失败 → 记录 raw，不中断整个进程
- [ ] 两 provider 的 turn 结束都能清理 pending / 关闭流
- [ ] 单测：坏 JSON、未知事件、断流

---

## Phase 2：核心对等（4–5 天）

### 2.1 Codex

- [ ] `turn/steer`：运行中插话，不新建 turn；`clientUserMessageId` 去重
- [ ] `item/plan/delta` → `plan.updated`
- [ ] `item/reasoning/textDelta` + `summaryPartAdded` → `reasoning.delta`
- [ ] `item/fileChange/patchUpdated` → `diff.updated`
- [ ] `item/mcpToolCall/progress` → `tool.updated`
- [ ] `item/commandExecution/terminalInteraction` → 终端卡
- [ ] `thread/items/list` 分页；长会话不一次性拉全量
- [ ] `thread/unarchive` / `thread/delete`
- [ ] 审批三元组：`approvalPolicy` + `approvalsReviewer` + `sandboxPolicy`
- [ ] 三档模式：只读 / 自动 / 完全访问；文案区分“不询问”和“自动批准”
- [ ] `thread/resume` 错误分类：`modelProviderMismatch`、`active writer`、`not loaded`
- [ ] `initialize` 30s 超时 + `Already initialized` 幂等 + retire
- [ ] 版本门：`<0.149` broken、`>=0.156` supported、中间警告

### 2.2 OpenCode

- [ ] `/api/session/{id}/context` → `context.updated`（2.x）
- [ ] `/api/session/{id}/history?after=` → 历史对账
- [ ] `/api/session/{id}/event?after=` → per-session SSE
- [ ] `/api/session/{id}/todo` / `/session/{id}/todo` → `plan.updated`
- [ ] `/api/session/{id}/diff` / `/session/{id}/diff` → `diff.updated`
- [ ] `/session/{id}/summarize` / `/api/session/{id}/compact` → 压缩
- [ ] `/session/status` → `status.changed`
- [ ] `/session/{id}/abort` / `/api/session/{id}/interrupt` 兼容
- [ ] 模型/agent/variant：先 switch 再 prompt；非法 variant 报错
- [ ] 同一 session prompt 串行；并发返回 `session_busy`
- [ ] 1.x `session.idle` + 2.x `session.execution.*` 都能结束 turn
- [ ] SSE 45s 静默判死 + 退避重连 + `lastSeq` 去重

### 2.3 产品层

- [ ] `ProviderRuntime` 接口 + capability 展示
- [ ] 会话菜单：rename/archive/delete/fork（按能力）
- [ ] 模型/模式选择器按 capability 禁用
- [ ] 消息流：文本/思考/计划/工具/diff/错误
- [ ] 错误条：可重试/需操作/不可恢复
- [ ] `clientMessageId` 去重
- [ ] 工具卡状态只前进不回退

---

## Phase 3：扩展能力（5–7 天）

### 3.1 Codex

- [ ] `thread/fork` + 命名
- [ ] `thread/revert` + git ref checkpoint
- [ ] `mcpServerStatus/list` + MCP 面板
- [ ] `mcpServer/tool/call` + 工具调用卡
- [ ] `mcpServer/resource/read` + OAuth（P2）
- [ ] `skills/list` + 技能面板
- [ ] `config/read` + `configRequirements/read` + 只读展示
- [ ] `config/value/write` / `config/batchWrite` 白名单 + 确认
- [ ] `permissionProfile/list` + 审批档位
- [ ] `account/read` + `account/login/start` + `logout`（本地）
- [ ] `account/rateLimits/updated` 缓存失效
- [ ] `review/start`（P2）
- [ ] `thread/attachment/*`（P2）

### 3.2 OpenCode

- [ ] `GET /api/session/{id}/context` 完整
- [ ] `POST /api/session/{id}/revert/stage|commit|clear`
- [ ] `POST /session/{id}/fork`（1.x）
- [ ] `GET /session/{id}/children`
- [ ] `GET /mcp` + `/api/mcp` 统一
- [ ] `POST /mcp/{name}/connect|disconnect`
- [ ] `GET /skill` + `/api/skill`
- [ ] `GET /agent` + `/api/agent`
- [ ] `GET/PATCH /config`、`/global/config`（白名单）
- [ ] `GET /provider/auth` + OAuth（P2）
- [ ] 2.x managed service：`service.json`、随机端口、密码、回收
- [ ] `/api/permission/saved` 列表/删除
- [ ] `/api/experimental/usage/limits` 统一额度快照

### 3.3 产品层

- [ ] Quota 面板统一 Codex / OpenCode 数据
- [ ] MCP/Skills 面板
- [ ] 会话 fork/revert 入口
- [ ] 登录状态/plan 显示
- [ ] 配置只读/白名单写入

---

## Phase 4：加固（3–5 天）

### 4.1 Chaos

- [ ] 运行中 kill app-server → turn failed + pending 清理
- [ ] 运行中 kill opencode serve → 重连后对账
- [ ] SSE 断流 45s → 重连 + 补历史
- [ ] 503 service_starting → 读重试 / 写不重放
- [ ] 未知路由 200 HTML → 不静默成功
- [ ] 慢 initialize 30s → kill + 下次恢复
- [ ] 两个客户端同时写同一会话 → 单写者提示
- [ ] 版本升级后 capability 缓存失效

### 4.2 观测

- [ ] 指标：probe 延迟、init 失败、turn 时长、审批延迟、SSE 重连、unsupported 次数
- [ ] 结构化日志：provider、session、turn、method、错误码；无 prompt 正文
- [ ] 脱敏：token/password/auth.json/环境变量
- [ ] 健康检查：每个 provider 独立状态

### 4.3 文档/政策

- [ ] `deployment` 配置：local / open_source / commercial / hosted
- [ ] commercial/hosted 禁止 app-server 订阅认证
- [ ] README 写明 Codex 政策原文链接与限制
- [ ] OpenCode 1.x/2.x 支持矩阵
- [ ] 升级/回滚说明

---

## Definition of Done（逐 provider）

### Codex

- [ ] probe 真实版本/能力/auth
- [ ] thread start/resume/list/read/rename/archive/delete
- [ ] turn start/steer/interrupt
- [ ] 文本/思考/计划/工具/diff/用量/状态/错误/完成
- [ ] 3 种审批 + permissions + userInput + elicitation
- [ ] pending 持久/取消/超时/幂等
- [ ] 断线重连历史一致
- [ ] 模型/审批档位可切
- [ ] 额度/账号状态
- [ ] MCP/skills/config（P2）
- [ ] 契约/E2E/chaos/安全测试

### OpenCode

- [ ] 1.x/2.x 代际识别
- [ ] session create/list/read/rename/delete/fork/revert
- [ ] prompt/model/agent/interrupt
- [ ] 文本/思考/工具/diff/todo/context/完成/错误
- [ ] permission `reply` + question/form
- [ ] SSE 水位/重连/对账/不可解码收尾
- [ ] 上下文/压缩/额度
- [ ] MCP/skills/config
- [ ] 契约/E2E/chaos/安全测试

---

## 接口覆盖核对（防止“漏了一整组”）

- [ ] Codex `account/*`：rateLimits/read、rateLimits/updated、read、login/start、login/cancel、logout
- [ ] Codex `thread/*`：start、resume、list、read、turns/list、items/list、fork、revert、name、archive、unarchive、delete、compact
- [ ] Codex `turn/*`：start、steer、interrupt
- [ ] Codex `item/*`：started、completed、agentMessage/delta、reasoning/*、plan/delta、commandExecution/*、fileChange/*、mcpToolCall/progress
- [ ] Codex `serverRequest`：commandExecution、fileChange、permissions、tool/requestUserInput、mcpServer/elicitation、tool/call、legacy 2 个
- [ ] Codex `mcpServer*`、`skills/*`、`config/*`、`permissionProfile/*`、`review/*`
- [ ] OpenCode `session/*`：create/list/read/rename/delete/abort/fork/revert/message/prompt/model/agent/todo/diff/summarize
- [ ] OpenCode `permission/*`、`question/*`、`form/*`
- [ ] OpenCode `event`/`global/event`/`api/event`/per-session event
- [ ] OpenCode `context`/`history`/`compact`
- [ ] OpenCode `mcp/*`、`skill/*`、`agent/*`、`config/*`、`provider/*`
- [ ] OpenCode `usage/limits`
- [ ] 所有 `N/A` 项在 inventory 有理由，不是遗漏

---

## 变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-28 | 初版：基于 Codex 0.171.0 / OpenCode 1.19.6 实测 |

---

## 发布核对（v0.9.15）

- [x] Codex / OpenCode 原生协议接入
- [x] 审批、steer、fork、todo、context、MCP/skills/config/account/quota
- [x] epoch pendingForms/approvals/todos 恢复
- [x] 断流/500/HTML 200/初始化超时 chaos 回归
- [x] 真实 Codex / OpenCode E2E（各 1 次审批）
- [x] Python 全量 480 passed
- [x] `npm run test:fleet` 74 passed
- [x] `npm run build` 通过
- [x] 版本号统一到 0.9.15
- [x] 发布说明 `docs/release-v0.9.15.md`
- [ ] 推送分支 / 合并 main / 发布 Release（待 JY 确认）
