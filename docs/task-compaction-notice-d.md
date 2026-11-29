# 任务 D · 上下文压缩提示：权威事件直通 + 展示 + 窄口径兜底

## 背景

用户的反馈：「AI 压缩了上下文，界面完全没提示，只看到用量突然掉一半，像失忆。」

独立评审（agy）核实后的真相：**Hermes / Codex / OpenCode 三家上游都已经有权威的"压缩完成"实时信号**，是 Studiolo 自己的适配器丢掉/写错了。本任务按方案 D 一次做完，并顺带修掉 3 个真 bug。

## 硬约束

1. **零轮询**：只允许在收到真实压缩事件的那一刻做**一次** `limit ≤ 8` 的 transcript 读取；不得新增定时器、不得每轮对账。
2. **不改 Hermes 源码、不改 Hermes config**（`~/.hermes/hermes-agent` 只可读）。
3. **messageId 必须与历史映射完全一致**，否则刷新后出现双卡：
   - Hermes：`sys-cmp-{row_id}`
   - Codex：`sys-cmp-{item.id}`
   - OpenCode：`sys-cmp-{info.id}`
   - 兜底推断：`sys-cmp-turn-{run_id}`
4. 不重做 S1–S7b 已落地的逻辑；不 commit；不改版本号。

---

## P0 · 三家权威事件直通

### P0.1 Hermes（`agent-node/agent_node/adapters/hermes_ws.py`、`daemon.py`）

1. `_handle_event()`（约 `:1385-1437`）新增分支，**当前完全没有处理 `status.update`**：
   - `payload.kind == "compacting"` → `emit` 一个新帧 `{"type": "SessionCompacting", "sessionId": sid, "runId": turn.run_id, "supported": True}`（瞬态，不落库）。前端据此显示「正在压缩上下文…」。
   - `payload.kind == "compacted"` →
     - **单次**取 `session.transcript(order="latest", limit=8, include_compacted="true")`（复用 `:718` 已有的调用参数）
     - 在返回行里找 `row_kind == "compaction"` 且 `row_id` **不在** `self._seen_compactions[sid]` 的最新一行
     - 找到 → 把 `row_id` 记入 `_seen_compactions[sid]`，发 `compaction_frame(compaction_record(row_id, at=..., summary=row["text"]))`，并附 `beforeTokens` = 该会话最近一次 `ContextUsage.usedTokens`（没有就不带）
     - 找不到 → **什么都不发**（Hermes 在锁竞争/取消时会发 `force_terminal=True` 的假完成，`conversation_compression.py:2505-2514` 仍报 `compacted`，库里并没有压缩）
   - `payload.kind` 其他值（含 `"process"`）保持现状不动（S7a 的逻辑不能改）。
2. `probe()` 的能力元组（`:468-470`）补上 `"context-compact"`（`compact_session` 早已实现，`:1205-1225`，但没声明导致 UI 不显示手动压缩入口）。
3. `daemon.py` 的 `map_external_gateway_event()`（`:218-236`）当前只放行 `status.update(kind="process")`：
   - 放行 `kind == "compacted"`，走与 P0.1.1 相同的"单次取证"逻辑（外部回合场景，runId 由 `_external_run_for` 提供）
   - `compacting` 在外部回合可选：允许但不强制
4. 历史/回放一致性：
   - `hermes_replay.py:252` 的 `_transcript_role()` 现在把 `row_kind == "compaction"` 直接当 None 丢掉 → 改为映射成压缩系统事件（与 `hermes_ws.py:196` 同样的 `compaction_record`），保证 epoch 模式下重开也能看到
   - `session_events.py` 的 `SessionEventLog.record()`（`:643-730`）增加 `SessionCompacted` 的记录分支（存 messageId + detail），使快照回放能还原

### P0.2 Codex（`agent-node/agent_node/adapters/codex.py`）

1. 类型匹配统一不区分大小写：`str(item.get("type") or "").lower() == "contextcompaction"`，覆盖 `:260`（rollout 历史用 PascalCase）、`:730`、`:924`、`:1045`。
2. **修 turnId 门控丢帧**（`:946-962`）：`item/completed` 命中 `contextCompaction` 时，**先于** `active/settled` 匹配直接处理——
   - 有活跃 turn → 用活跃 run 发 `SessionCompacted`
   - 无活跃 turn 但有外部回调 → 走 daemon 外部回合路径发
   - 都没有 → 丢弃（保持原有"未知回合不复活"的语义）
   - 用 `item.id` 去重（同一 id 只发一次；手动压缩的 future 路径不能重复发）
3. 手动压缩路径（`:921-926`）保持可用，但要与上面共用同一去重集合。

### P0.3 OpenCode（`agent-node/agent_node/adapters/opencode.py`）

1. v2（`:1636-1661`）：`etype` 匹配集合改为
   `{"session.next.compaction.ended", "session.next.compaction.ended.1", "session.compaction.ended", "session.compacted"}`
   （契约见 `agent-node/tests/fixtures/opencode/openapi.json`，里面是 `session.next.compaction.ended(.1)`）。
2. v2 补 `seen_compactions: set[str]` 去重（v1 在 `:1236` 已有），基线从当前历史里收集，避免重连后重发旧边界。
3. v1 `_opencode_compaction()`（`:98-116`）在摘要为空时返回 `None` → 改为返回最小 `compaction_record`（`summary=""`，id 用 `info["id"]` 或事件 id），不再静默吞掉。

---

## P1 · 展示（`src/`）

1. `src/types/fleet.ts` 的 `ChatSystemEvent`（`:467-471`）`detail` 增加可选字段：
   `beforeTokens?: number`、`afterTokens?: number`、`capacityTokens?: number`、`inferred?: boolean`。
2. `src/services/chatHelpers.ts:450-456` 的 `systemEventLabel()`：
   - 有前后用量：`上下文已压缩 · 142k → 48k（71% → 24%）`（用 `formatTokenCount`，见 `src/services/tokenUsage.ts:249-258`）
   - 有前用量无后用量：`上下文已压缩 · 压缩前 142k`
   - `inferred: true`：`上下文用量骤降 · 约 142k → 48k（可能已自动压缩）`
   - 其余保持现有文案
3. `src/components/chat/AgentChatThread.vue`：
   - 折叠卡详情里同时显示摘要与 token 变化（摘要为空时保留现有「该代理未提供可读的压缩摘要。」）
   - 收到 `SessionCompacting` 时，在当前回合的进度指示上显示瞬态「正在压缩上下文…」（不进消息列表），收到 `SessionCompacted` 或回合结束时清除
4. `src/stores/fleet.ts`：
   - 新增 `contextCompacting: Record<string, boolean>`
   - `SessionCompacted` 处理：若同 `messageId` 已存在则**原地更新 detail**（补 `afterTokens`），不新增气泡
   - 后续 `ContextUsage` 到达且该会话 30 秒内有过压缩 → 用同一 `messageId` 回填 `afterTokens`（只更新，不改时间线位置）

---

## P2 · 窄口径兜底（只在 `daemon.py`）

对每个 `(provider, session_id)` 维护：`prev_used、prev_capacity、prev_model、prev_estimated、turns_seen、last_authoritative_at、last_manual_compact_at、last_model_change_at`。

**白名单：仅 `antigravity`**（Hermes 有权威信号；Codex/OpenCode 有权威信号；非 LOCAL Hermes 无法从节点侧判定，宁可不猜）。

只有同时满足 6 条才发 `SessionCompacted`（`detail.inferred = true`，`messageId = sys-cmp-turn-{run_id}`）：
1. `turns_seen >= 2` 且已建立 `prev_used`（冷启动/首帧只建基线）
2. `prev_used >= 24_000`，`prev_used - curr_used >= 16_000`，`delta / prev_used >= 0.30`
3. `curr_model == prev_model` 且 `curr_capacity == prev_capacity`（比绝对 token，不比百分比）
4. `prev_estimated == curr_estimated`（估算口径变了只更新基线）
5. 该会话不在 `_compacting_sessions`，距最近一次手动 `session.compact` ≥ 15s，本回合未发过权威事件
6. 属于白名单 provider

---

## 测试要求（缺一不可）

| 模块 | 用例 |
|---|---|
| Hermes | ① `status.update(compacted)` + 新 compaction 行 → 发 `SessionCompacted`，messageId 与历史一致；② 同样的帧但**没有**新行 → 不发（假完成）；③ `compacting` → 发 `SessionCompacting`；④ 同一 row_id 重复事件只发一次；⑤ `probe()` 含 `context-compact` |
| Hermes 回放 | `row_kind=compaction` 在 epoch 回放里产生压缩事件而不是被丢弃 |
| Codex | ① 小写/大写 item 都能识别；② `item/completed(contextCompaction)` 在 turnId 不匹配时不丢；③ 同一 item.id 只发一次；④ 手动压缩不重复发 |
| OpenCode | ① v2 四种事件名都命中；② 重连后不重发旧边界；③ 空摘要不再返回 None |
| 前端 | ① `systemEventLabel` 三种文案；② `SessionCompacted` 同 messageId 更新而非新增；③ `SessionCompacting` 只影响瞬态指示；④ 推断事件带 `inferred` 文案 |
| 兜底 | ① 满足 6 条才发；② 切模型/窗口变化不发；③ 手动压缩后 15s 内不发；④ 非 antigravity 不发；⑤ 冷启动首帧不发 |

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
```
基线：agent-node `1 failed, 580 passed`（唯一失败是 `.venv` 缺 `alembic` 的既有 e2e）；`test:fleet` 83；`vue-tsc` / `build` 通过。**不得新增失败**。

## 交付格式

同以往：改动文件（file:line）、与规格不一致处、门禁真实输出、中断续跑点。另外单列「三个 bug 的修复各用哪条用例锁住」。
