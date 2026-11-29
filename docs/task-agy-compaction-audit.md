# 任务（给 agy）：压缩提示方案 D 落地后的**缺口审计**

你上一轮给出了方案 D。代码已经按 D 实现并合入（`b8beae5` + `61f3ba4`，main 已到 `8fd067f`）。现在请你**只做审计**：找出这次实现**仍然缺什么**。不要重写方案，不要客套。

## 已实现的内容（本地可读）

| 块 | 文件 | 要点 |
|---|---|---|
| Hermes 实时 | `agent-node/agent_node/adapters/hermes_ws.py`（`_handle_event` 的 `status.update` 分支，约 `:1472`；`compaction_from_transcript` 约 `:1239`） | `compacting` → `SessionCompacting`；`compacted` → 单次 `transcript(limit=8)` 取证，命中新 `row_kind=compaction` 才发卡；`probe` 补了 `context-compact` |
| Hermes 外部回合 | `agent-node/agent_node/daemon.py`（`_confirm_external_hermes_compaction` 约 `:535`） | 外部 `status.update(compacted)` 也走单次取证 |
| Hermes 回放 | `adapters/hermes_replay.py`（`transcript_compaction`）、`session_events.py:694` | epoch 模式保留压缩边界；事件日志记录 `SessionCompacted` |
| Codex | `adapters/codex.py`（`_complete_compaction` 约 `:934`，`item/completed`） | 类型不区分大小写、在 turnId 门控前处理、按 `item.id` 去重 |
| OpenCode | `adapters/opencode.py`（`:98-116`、`:1242-1257`、`:1636-1661`） | v2 四种完成事件名 + `seen` 去重；v1 空摘要落最小卡 |
| 兜底 | `daemon.py`（`_observe_compaction_usage` 约 `:830`，六门控约 `:889`） | 仅 `antigravity`，`detail.inferred=true` |
| 前端 | `src/stores/fleet.ts`（`SessionCompacting`/`SessionCompacted` 约 `:3179-3195`）、`src/services/chatHelpers.ts:451`、`src/components/chat/AgentChatThread.vue:2632`、`:3086` | 同 messageId 原地更新、30s 回填 afterTokens、推断文案、瞬态提示 |
| Core 白名单 | `backend/app/fleet/hub.py:116` | 放行 `SessionCompacting` |

## 我自己审计出的 5 个缺口（请逐条确认/反驳，并补充我漏的）

1. Codex / OpenCode 只有完成卡，没有「正在压缩…」瞬态（Codex 的 `item/started` 未处理 `contextCompaction`；OpenCode v2 的 `session.next.compaction.started` 未消费）。
2. 非 LOCAL 的 Hermes 会话（QQ/Telegram/飞书）上游不推 `status.update`，实时无提示，只能等重开历史。
3. 压缩**失败**没有提示：Hermes 会发 `⚠ Codex app-server compaction failed` 之类的 warning 状态，未映射。
4. Antigravity 仅有阈值推断（可能漏报/极端误报）。
5. 外部/后台回合只有完成卡，没有「开始」瞬态。

## 请重点审这些地方（能给出 file:line 就给出）

1. **状态机完整性**：`SessionCompacting` 在所有终止路径上都能被清掉吗？（回合结束、失败、取消、审批阻塞、断线重连、切换会话、切模型）
2. **重复与顺序**：同一回合内连续两次压缩、压缩恰好跨 `turn/completed`、压缩后紧跟 steer/approval，会不会产生重复卡、错序卡，或把 `afterTokens` 回填到另一张卡？
3. **messageId 一致性**：实时帧与 `get_history()` 的 id 是否在**所有**分支都一致（含 Hermes 两种协议 `canonical`/`legacy`、外部回合、epoch 回放、OpenCode v1/v2、Codex 手动与实时）？
4. **落盘与快照**：重连后 `snapshot`/`session.older` 翻页能否还原压缩卡？`SessionCompacted` 的 detail（含 `beforeTokens`/`afterTokens`/`inferred`）是否被持久化并在快照里透出？
5. **兜底推断**：六门控的实现与规格是否一致？`prev_used` 基线在哪些路径会被错误重置（切模型、重连、多标签）？会不会把「压缩后立刻又长回去」误判成两次？
6. **跨端**：手机（同一 Vue 包）与桌面表现是否一致？Core 的 hub 白名单是否足够（还有哪些帧类型没放行）？
7. **未覆盖 provider**：Antigravity 之外，还有没有别的地方会产生压缩却没走这套（例如 Hermes 的 subagent、OpenCode 的子会话、Codex 的 background terminal）？

## 输出格式

1. 一张表：`缺口 | 证据(file:line) | 用户可见影响 | 严重度 P0/P1/P2 | 最小修复`
2. 对我那 5 条的逐条裁决（确认/反驳/需要改造）
3. 你认为**必须修**的（P0）与**可以不做**的，各列一行结论
4. 不要给完整实现代码，给最小修复点即可
