# 任务（给 agy）：上下文压缩「该不该提示、在哪提示」的独立复核

你是独立评审，不要客气。下面是我们已经查清的事实与三个候选方案，请给出裁决、证据和更优解。

## 背景

产品：Studiolo（Tauri + Vue 桌面/安卓客户端），后端是 agent-node（Python），对接四家 Agent：
Hermes（WS 网关）、Codex（app-server JSON-RPC）、OpenCode（HTTP+事件流）、Antigravity（ACP，自研适配）。

用户诉求：「AI 把上下文压缩了，界面上完全没提示，用户只看到上下文用量突然掉一半，像失忆。」

## 已核实的事实（file:line 可复查）

1. **Hermes 默认静默**
   - `~/.hermes/hermes-agent/hermes_cli/config_defaults.py:568-580`
     `compression.progress_notices: False`，注释原文 “routine compression progress statuses … filtered as noise. Failure notices and manual /compress feedback are always visible.”
   - `~/.hermes/hermes-agent/gateway/run.py:321-345` 进度提示走同一个开关门控。
   - 自动压缩只在会话数据库里留痕：`messages.compacted=1` / `display_kind` 空 / 内容里含 `⟪HERMES-CONTEXT-COMPRESSION: …⟫`（`agent/compression_marker.py:19`），**不会**作为独立事件推给客户端。

2. **Studiolo 已有渲染能力，但缺信号**
   - `agent-node/agent_node/adapters/hermes_ws.py:196`：**读历史**时把 `row_kind=compaction` 的行翻成 `compaction_record`；
   - `agent-node/agent_node/adapters/base.py:20-34`：`compaction_record` / `compaction_frame`，帧类型 `SessionCompacted`；
   - `src/stores/fleet.ts:3151-3165`：实时只处理 `SessionCompacted`；
   - `src/services/chatHelpers.ts:450-456`：文案「上下文已压缩」「… 保留最近 N 轮」；
   - `src/components/chat/AgentChatThread.vue:2625-2640`：折叠卡渲染，摘要为空时写「该代理未提供可读的压缩摘要。」
   - 结论：手动压缩（`fleet.compactSession` → `session.compact`）有完整反馈；**自动压缩没有任何实时入口**。

3. **Codex / OpenCode 其实有权威信号**
   - Codex：协议 item `ContextCompaction`（`agent-node/agent_node/adapters/codex.py:260` 历史、`:730` 历史构建里都处理了），但实时通知路径 `_dispatch_notification` 是否转发该类 item 未确认。
   - OpenCode：`_opencode_compaction()`（`agent-node/agent_node/adapters/opencode.py:98-116`）解析 `message.type == "compaction" && status == "completed"`，目前主要用于历史/用量边界。
   - Antigravity ACP：未见压缩概念。

4. **约束**
   - 刚刚删掉了 2 秒轮询（`fetch_transcript`），**不允许**为这件事把轮询请回来；
   - 不修改 Hermes 本体代码（它在本机跑，升级会被覆盖）；可以改 Hermes 的 **config**；
   - 要同时覆盖四家 provider，不能只对 Codex 好看。

## 三个候选方案

- **A. 打开 Hermes 的进度通知**：`compression.progress_notices: true`。担心：compacting / preflight / retry 全推进聊天，噪音大，且影响所有客户端。
- **B. 前端按"上下文用量骤降"推断**：每轮刷新 `session.context.read` 的用量，若 token 数环比下降超过阈值（如 25%）则本地插一条系统事件「上下文已压缩（约 42% → 18%）」。纯前端，零上游改动。
- **C. 节点侧对账历史**：每轮结束比对 compaction 行是否新增。等于变相轮询，我倾向否决。

## 请回答（按顺序，能给 file:line 就给）

1. 对 A/B/C 逐条裁决：采纳 / 改造后采纳 / 否决，理由各一句，不要客套。
2. **我们漏掉的权威信号**：Codex 的实时通知里是否真的会出现 `contextCompaction` item？OpenCode 的 `/event` 流里 `compaction` 事件是否带 sessionID 与完成态？Hermes 的 WS 是否有任何 "compacted" 状态帧（包括 `status.update`）在自动压缩时会出现？逐条给出你查到的位置或明确说"未找到"。
3. 推荐的最小实现：检测点放在哪一层（适配器 / daemon / 前端 store），判定规则的具体阈值与判据（如何避免把「切换模型导致窗口变小」「手动压缩」「新会话」误判成自动压缩），以及去重键。
4. 展示形态：系统事件折叠卡 / 工具卡 / 顶部横幅 / 用量仪表旁的小字，选一个并说明为什么。是否需要显示压缩前后的 token 数。
5. 风险清单：至少 3 条会让用户看到"假提示"或"该提示时没提示"的场景，以及对应的兜底。
6. 如果有比这三条更好的方案，直接写出来，不要拘泥于我给的选项。

## 交付格式

Markdown，直接给结论表格 + 分点论证，不要写"综上所述"这种套话。
