# 任务：压缩提示 P-0 冒烟 + P-1 修复（不走 P-2）

计划来源：`docs/task-agy-canonical-plan.md`、`docs/eval-canonical-gateway.md`。
本任务**只做 P-0 协议级冒烟 + P-1 代码修复**。**不要改生产配置、不要切换连接目标、不要 commit。**

## 环境事实（已实测，直接采信）

- 生产节点连 legacy `http://127.0.0.1:9119`（`_canonical=False`），**没有** `session.transcript`（`-32601`）。
- canonical 网关 `ws://127.0.0.1:49383/api/ws`（launchd `ai.hermes.gateway`），用 `hermes gateway attach` 取 ticket，`session.transcript` 可用；缺 `session.activate/open`，改走 `session.mutate` / `stats`。
- 适配器 `agent-node/agent_node/adapters/hermes_ws.py` 已有 `_canonical` 分支（12 处）。
- 前端 `contextCompacting` 目前只在 `Completed` 分支清除（`src/stores/fleet.ts:3265` 附近）。

## 硬性禁止

1. **不得向用户真实会话发送 prompt**（`20261129_*` 等）。只能在 `session.create` 出来的临时会话里发。
2. 不改 `~/.hermes/hermes-agent` 源码/配置，不改 `~/.hermes/studiolo-node/config.json`。
3. 不引入轮询；只允许事件驱动的单次读取。
4. 不 commit、不改版本号。

---

## P-0 · 协议级冒烟（写脚本，输出结论表）

在 `scripts/` 下新增 `scripts/probe_canonical_gateway.py`（可复跑），做以下事并把结果打成表：

1. `hermes gateway attach` 取 `url` / `protocols`（**不要打印 ticket**）。
2. 连上后逐项验证：
   - `session.create` 建一个临时会话（标题 `studiolo-compaction-probe-<ts>`）
   - `session.resume` 该会话，`prompt.submit` 发一句「只回复 OK」，收集帧直到 `message.complete`，记录：是否收到 `TextDelta`、`message.complete`、`status.update(kind=...)`、`session.usage` 事件
   - `session.transcript(order="latest", limit=20)` → 打印每行 `row_kind` 与字段名集合（U3：压缩行/工具行的 schema）
   - `session.mutate` 的 `rename` / `workspace` / `delete`（在临时会话上）→ 记录返回字段，确认无 `-32601`/`invalid_params`
   - `session.stats` / `session.context_breakdown` → 记录是否含 `usedTokens`、`capacityTokens`
   - `session.steer` 空参 → 只确认方法存在（不实际打断）
   - Unix socket `/Users/zjy/.hermes/gateway.sock`：发 `{"command":"identify"}`，**记录返回 JSON 的字段结构**（U5），并确认 `api_origin` 的精确键路径
3. **U1（旧会话）**：只对一条旧会话 id 调 `session.resume`（**不 submit**），记录是否返回 `runtime_id`/`cwd` 或报错；明确写「未发消息，仅验证 resume」。
4. 清理：`session.mutate(delete)` 删掉临时会话。

输出：终端打印 markdown 表 + 结论（每条 U1–U6 的实测结果），并把同样内容写到 `docs/probe-canonical-gateway-2026-11-29.md`。

---

## P-1 · 代码修复（4 项）

### P-1.1 瞬态卡死（缺口 #1）

- `agent-node/agent_node/adapters/hermes_ws.py`：`status.update(kind="compacted")` 但 `compaction_from_transcript()` 返回 `None` 时，发 `{"type":"SessionCompacting","active":False,...}` 清态；`status.update(kind="warn")` 且文本含 `compact` 时同样清态并发一条 `Notice`（level=error，文本保留原文）。
- `src/stores/fleet.ts`：`applyWsEvent` 在收到该会话的 `TextDelta` / `ThoughtDelta` / `ToolCall` / `ToolCallUpdate` / `PermissionRequest` / `Failed` 时清除 `contextCompacting[sKey]`（不要等 `Completed`）。
- `src/stores/fleet.ts`：`SessionCompacting` 支持 `active === false` 清态。

### P-1.2 legacy 手动压缩与状态词（缺口 #2）

- `hermes_ws.py compact_session()`：legacy 分支同时接受 `result.get("compressed")` 与 `result.get("status") == "compressed"`；返回体里若有 `before_tokens`/`after_tokens`，直接带进 `detail`（`beforeTokens`/`afterTokens`）。
- `_handle_event`：`status.update` 的 `kind` 兼容 `compressing`（手动压缩）→ 视同 `compacting`。

### P-1.3 afterTokens 落盘回填（缺口 #3）

- `daemon.py`：每个 `(provider, session_id)` 记录最近一次权威压缩的 `messageId`（30 秒窗口）。窗口内收到该会话的 `ContextUsage`/`ContextSnapshot` 且 `usedTokens` 与 `beforeTokens` 不同时：
  - 发一帧 `SessionCompacted`（同 `messageId`，`detail` 里补 `afterTokens`、`capacityTokens`）
  - 同时写入 `SessionEventLog`（**更新**已存在的 `context.compacted` 事件 detail，不是新增一条）
- `session_events.py`：`context.compacted` 允许同 `messageId` 的 detail 合并（后者覆盖前者字段）。
- `src/stores/fleet.ts`：回填时允许 `ContextSnapshot` 参与（当前写死 `!snapshot`），并校验同 `runId`/30s 窗口。
- `src/services/chatHelpers.ts`：只有 `afterTokens`、没有 `beforeTokens` 时也要显示变化（`if (change)` 而不是只判 before）。

### P-1.4 epoch 快照的压缩行来源（缺口 #4）

- `hermes_ws.py`：`_read_snapshot_transcript()` 在 `self._canonical` 为真时，改用 WS `session.transcript` 分页（保留 `row_kind=compaction`）；非 canonical 才走 REST `/api/sessions/{id}/messages`（并补 `Authorization` 头，如果当前没有）。
- 确认 `hermes_replay._transcript_role()` 不再丢弃 `row_kind=compaction`（P0 已改过，这里只做回归确认）。

---

## 测试要求

| 模块 | 用例 |
|---|---|
| Hermes | `compacted` 无新行 → 发 `active:false` 清态；`warn` 含 compact → 清态 + Notice；legacy `status=="compressed"` 被识别；`compressing` 视同 compacting |
| daemon | 30s 内 `ContextUsage` 回填同 `messageId` 并落盘（重复帧不产生第二条事件）；`ContextSnapshot` 也能回填；过期帧不回填 |
| session_events | 同 `messageId` 的 detail 合并（不新增行） |
| 前端 | 任一续流帧清 `contextCompacting`；`SessionCompacting{active:false}` 清态；只有 afterTokens 时标题显示变化 |
| 回放 | canonical 模式下 `_read_snapshot_transcript` 走 WS transcript（用假网关断言调用方法名）；legacy 仍走 REST |

## 门禁

```bash
cd /Users/zjy/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd /Users/zjy/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
```
基线：`1 failed, 608 passed`（唯一失败是 `.venv` 缺 `alembic`）；`test:fleet` 85。**不得新增失败。**

## 交付

1. `docs/probe-canonical-gateway-2026-11-29.md`（P-0 结果表 + U1–U6 结论）
2. 改动文件清单（file:line）
3. 门禁真实输出
4. 明确回答：**基于 P-0 结果，P-2 应该走 A 还是 C**（只给判断和依据，不要改配置）
