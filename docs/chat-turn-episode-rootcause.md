# 聊天记录「回合 / 任务」渲染问题：前因后果与方案

> 记录时间：2026-12-03
> 范围：Studiolo 移动端 / 桌面端聊天（provider = Hermes），空间视图与光弹不在本文范围
> 结论一句话：**Hermes 的 turn 是真实执行单位（后台任务期间确实会结束）；问题在于我们既没有「任务（episode）」这个实体，又按「消息」而不是「回合」渲染，还把进程状态当成工具步骤。**

---

## 1. 问题

用户只发了一次「继续」，同一条任务在界面上被画成两块助手内容：

| 块 | 内容 | 样式 |
|---|---|---|
| 第一块 | 「用时 1 分钟 22 秒」+ 正文「构建中……测试数据我先留着……」 | 有底部操作栏（`665 tok 8 t/s`、21:39） |
| 第二块 | 「工作步骤 · 3 步」+ 正文「装好了，应用已启动（PID 11971…）」+ P0/P1/P2 表格 | 没有第一块那样的操作栏 |

用户追问：**Hermes 做后台任务时这一轮已经结束了，后台完成才发起新一轮——这种情况下「同一轮」该怎么建模？**

---

## 2. 已证实的事实

### 2.1 Hermes 的回合模型

- turn 是真实执行单位，后台任务启动后本轮 `completed`；
- 后台进程完成时，Hermes 写入一条 `display_kind = process_complete` 的 **user 行**，再开新 turn；
- Hermes 消息表还带这些 `display_kind`（本会话统计）：

| display_kind | 数量 | 含义 |
|---|---|---|
| `process_complete` | 430 | 后台进程完成 |
| `steer` | 27 | 运行中插话 |
| `internal_notification` | 12 | 内部通知 |
| `async_delegation_complete` | 12 | 子代理批次完成 |
| `model_switch` | 7 | 模型切换 |
| `auto_continue` | 1 | 自动续跑 |
| `hidden` | 16 | 压缩摘要等不该显示的 |

gateway REST `/api/sessions/{id}/messages` 暴露了 `display_kind`，但 `agent-node/agent_node/adapters/hermes.py:39-134` 的 `_gateway_history()` **完全没有读这个字段**。

### 2.2 真实数据：那个「继续」回合

Hermes DB（`~/.hermes/state.db`，session `local-c3552b52…`）：

| id | role | display_kind | 内容 | 时间 |
|---|---|---|---|---|
| 43823 | assistant | — | tool_calls: terminal（后台 build） | 21:40:05 |
| 43824 | tool | — | `{"output":"Background process started","session_id":"proc_08ff03c7a0bd",…}`，`tool_call_id=call_5df1…` | 21:40:08 |
| 43825 | assistant | — | 正文「构建中…测试数据我先留着…」 | 21:40:19 |
| 43827 | user | **process_complete** | `[IMPORTANT: Background process proc_08ff03c7a0bd completed …]` | 21:48:40 |
| 43828 | assistant | — | tool_calls: terminal（install） | 21:48:50 |
| 43830 | assistant | — | 正文「装好了…」+ P0/P1/P2 表 | 21:49:32 |

节点事件日志（`~/.hermes/studiolo-node/session_events.db`，epoch `fa39c5ad…`）里，后台完成触发的是一个 external run：

| seq | 事件 |
|---|---|
| 94375 | 原「继续」回合 `8e984e0d…` 结束，status = completed |
| 94377 / 94379 | 旧后台进程输出，被记成伪工具 `proc-proc_262858232c81`（该进程启动于更早的消息 43543） |
| 94380 | 本次 build 完成状态，被记成伪工具 `proc-proc_08ff03c7a0bd` |
| 94382 / 94383 | 真实 install 调用 `call_a134d45f…` |
| 94493 | 该 external run 结束 |

用仓库 `fold()` 直接复演这段真实事件：**1 条 assistant、3 个 toolCalls、593 字正文** → 前端 `stepCount = 3`。

**「3 步」= 2 个进程伪工具 + 1 个真实 install。**

### 2.3 前端渲染规则

- `groupThreadTurns()` 只合并「相邻、且没有 text/media 的 assistant」，正文或 system 行都 flush（`src/services/messageSegments.ts:557-569,620-657`）；完全不看 runId。
- `.msg-foot` 只在 `row.msg.text` 等条件成立时渲染（`src/components/chat/AgentChatThread.vue:2927-3025`）；纯工具行没有操作栏、token、时间。
- `stepCount` 是整行 / 整组的工具数，却传给每张 WorkLog（`AgentChatThread.vue:2847`；`messageSegments.ts:551-555,616`）。
- WorkLog 标题按单步 / 多步 / epoch 分支（`src/components/chat/WorkLog.vue:64-80`）：单步「用时…」或「用时未记录」，多步「工作步骤 · N 步」。

所以两块内容不同 → 必然走不同分支 → 样式不可能一样。

### 2.4 第二块为什么没有操作栏

**尚未证实**，有两个候选（需要当时那条消息的原始 JSON 才能定论）：

1. 那条消息的 `streaming` 未清，整条 `.msg-foot` 被隐藏（`AgentChatThread.vue:2928` 要求 `!row.msg.streaming`）；
2. 外部 `Completed` 丢掉了 `usage/durationMs`（`daemon.py:386-394`），快照也没映射 `turns[].usage/duration`（`fleet.ts:4064-4071`），所以即使有操作栏也没有 `665 tok 8 t/s` 和用时。

---

## 3. 根因（四层链条）

1. **Hermes 的 turn 真的会结束**：后台任务期间这一轮 completed；完成通知以 user 行开新 turn。
2. **adapter 丢了语义**：`_gateway_history()` 不读 `display_kind`，也不建立任务链；「续跑」和「用户新说的话」到前端长得一样。
3. **前端按「消息」画，不按「任务」画**：正文或系统通知一出现就断组，同一任务被切成多块。
4. **计数与样式按块计算**：进程状态被当成工具步骤（`daemon.py:232-269` → `fleet.ts:2951-2974`），步数虚高；`stepCount` 是整行的，却传给每张卡；footer 有独立的渲染条件。

**一句话：不是「没识别同一轮」——是数据里根本没有「任务」这个东西，而 turn 又确实结束了。**

---

## 4. Codex 只读复核（2026-12-03 凌晨）

### 4.1 结论

- 根因分布在节点与前端：节点把后台进程输出转成独立工具项，并让续跑沿用已存在的 external runId；前端再按「相邻无正文」合并，造成任务归属、步骤计数和展示边界不一致。
- 真实日志已能解释「3 步」；第二块无操作栏的原因**无法证实**（缺当时 live 状态）。
- 仅按 turn 合并不能治本，需要先修身份与事件语义，再建立跨轮任务关系。

### 4.2 对我先前判断的修正

| 我之前的说法 | 复核结果 |
|---|---|
| 历史回放没有 proc 帧，刷新会恢复成 1 步 | **错**：节点事件日志保存了伪工具，fold 之后仍是 3 步；只有 gateway REST 历史没有 |
| `_gateway_history` 严格 1:1 | **不准确**：tool 结果会折回 assistant 的工具对象 |
| proc 伪工具抬高步数 | **成立**，且 key 会分裂：`proc-proc_xxx`、`proc-npm`、`proc-latest` 都可能出现 |

### 4.3 额外发现

- `scheduleBackgroundSummary` 会在 `proc-*` 完成时注入一条假用户 prompt（`fleet.ts:2979-2982,4761-4781`），删伪工具时必须一起删。
- `chat_history.py:115` 把 `toolCalls` 挂到了 `user` 行；`sessionSync` 增量接口从未被调用（`fleet.ts:4114` 直接 throw）；`hidden` 在 REST 与 WS 两处都漏；`fold_ordered` 把工具 meta 嵌套在 `call["meta"]`，前端读不到标题/媒体/子代理 ID。
- 仓库实际有 **6 套** transcript 路径（Node 事件日志、Hermes canonical replay、WS `_transcript_history`、REST `_gateway_history`、Core `chat_history`、内存 `SessionStream` / ACP `_history`）。

---

## 5. agy 目标架构方案（gemini-4-neon xhigh，只读设计）

### 5.1 一句话

**Provider 是执行事实源；AgentNode 的 `session_events` 是单会话唯一真相源，确定性地产出 `Episode / Turn / Parts`；Core PostgreSQL（FORCE RLS）是跨设备同构读副本；客户端只按 `(epoch, seq)` 增量消费 `Episode` 视图，零猜测。**

### 5.2 权威边界（摘要）

| 实体 | 真相源 | 投影 | 允许丢 | 必须保序 |
|---|---|---|---|---|
| turn | Provider 运行时 + Node 事件日志（优先 admission_id / turn_id） | Core `chat_turns`、客户端内存 | 否 | 是 |
| episode | Node 事件日志（`episode.*` + `session_episodes`） | Core `chat_episodes`、客户端 `EpisodeView` | 否（可重算） | 是 |
| message / parts | Node 事件日志（`part.appended`） | Core `chat_messages.parts_json`、客户端加密缓存 | 缓存可丢 | **严格保交错序** |
| usage | Provider 精确计数写入 `turn.ended` | Core `chat_turns.usage_json` | 前端估算可丢 | 绑 turn |
| 通知 / display_kind | Provider `display_kind` + Node 类型化事件 | Core / 客户端可见视图 | 否 | 是 |
| 进程 / 子代理 | Provider 注册表 + Node `session_processes` 因果表 | 原工具卡内联状态、活动抽屉 | chunk 可裁剪 | 状态与归属不可丢，**永不建工具或 turn** |

### 5.3 数据模型（三层）

- **Node（SQLite WAL）**：`session_events` 加 `episode_id / turn_id`，新增事件 `episode.opened/linked/state`、`turn.alias`、`part.appended`、`process.bound/output/exited`、`notice.typed`、`message.steer`；新表 `session_episodes`、`session_turns`、`session_processes`。
- **Core（PG + RLS）**：新表 `chat_episodes`；`chat_turns` 加 episode / parent / causation 字段；`chat_messages` 加 `display_kind / hidden / parts_json`；`proc-*` 永不落库。
- **客户端**：只留一套加密缓存，删除有损 `messageCache`；渲染只认 `EpisodeView`。

### 5.4 状态机（完成权）

- **Turn**：`queued → running → completed | failed | cancelled | interrupted`，完成权在 Provider。
- **Episode**：`running ⇄ waiting_background ⇄ waiting_gate → completed | failed | interrupted`，完成权在 Node。
- turn completed 但本 episode 还有 `running` 的进程 / 异步 delegation → episode 进 `waiting_background`；
- 续跑按 `process_id / delegation_id → session_processes.episode_id` 归并；
- 等待期间用户已发新 prompt：旧续跑新开 `continuation` episode 挂 `parent_episode_id`，绝不倒插进新气泡；
- 全部后台退出 + 2s 宽限无新 turn → 收敛为 `completed`。

### 5.5 渲染契约

- 一个任务一个区块；正文 / 图片 / 步骤按 `seq` 交错；
- 每张 WorkLog 只数**自己的**工具；进程输出只更新发起它的原工具卡，零伪工具；
- 通知在 episode 内联，压缩是会话级分隔线；
- 整条 episode **只有一个 footer**（汇总用量、按各 turn 活跃耗时算 t/s、后台等待单独标注）；
- 操作全部绑稳定 ID（`episodeId / turnId / partId`），废弃 `sourceIndex`。

### 5.6 四阶段迁移（每段可回滚，切完即删旧代码）

| 阶段 | 交付 | 可删旧代码 |
|---|---|---|
| P1 | Node 语义 + 单一序号：`process.*` 取代 `proc-*`，`episode.*` 落盘，所有帧先落库拿 `(epoch, seq)` 再推 WS | `daemon.py` 的 proc 映射、第二套序号 |
| P2 | 单一投影器 + Core 同构：删 REST/WS 两套 history 折叠，Core 建 `chat_episodes`，输出同构 `EpisodeSnapshot` | `_gateway_history`、`_transcript_history`、旧 fold |
| P3 | 前端 Episode 视图 + 真增量：接通 `events.since`，删启发式分组、`sourceIndex`、`messageCache` | `messageSegments.ts:544-661`、`chatHelpers.ts:473-523`、`systemNotices.ts`、legacy 同步分支 |
| P4 | 跨 provider / 编排闭环：Codex、OpenCode、agy 归到同一套 episode | 各 adapter 私有 history 拼装 |

旧会话首次打开时一次性重建（`projection_version=2`）：有因果证据才合并，无证据一律 1 turn = 1 episode。

### 5.7 三大易错决定

1. 用时间窗或「相邻无正文」猜合并，而不是因果边；
2. 用合成大 Episode 抹掉 Turn 实体（会丢单轮 usage、checkpoint、retry/branch）；
3. 保留 legacy / REST / 明文缓存作为 fallback（刷新前后变形的根因）。

### 5.8 不要抄 T3 / Orca 的地方

- 单机本地库当全局真相（Studiolo 要多端 + RLS）；
- 纯内存 `settledRuns` 管后台归属（重启即丢）；
- 「1 prompt = 1 turn = 任务完结」假设（Hermes 后台天然跨 turn）；
- 同版本强耦合与全量覆盖快照（跨公网移动端必须 `serverCapabilities` 协商 + 边界游标分页）。

---

## 6. 其他项目是怎么做的

| 项目 | 模型 | 后台 / 续跑 | 值得抄 |
|---|---|---|---|
| **Codex app-server**（OpenAI，开源） | `thread → turn → item`；`turn/start|steer|interrupt`；`turn/started|completed`、`item/started|completed|delta` | 后台 shell 可超过 prompt 存活，客户端 post-settle/wake 继续收 | 回合一等公民；`thread/turns/list` + `items/list` 分页，不全量 hydration |
| **T3 Code** | 多 provider 归一到单一事件 union（driver 判别） | `preserveRuntimeOnSettledInterrupt`：prompt 结束但运行时保留；运行中 prompt = steer | `update_steps` 工具调用合成 plan；差异关在 adapter |
| **Orca** | session 为中心，导入 provider 原生 transcript | 保留每个会话；resume 优先 | 不自造第二套历史 |
| **OpenAI Responses（background）** | 一次 response = 一段执行，`previous_response_id` 串成链 | webhook / 轮询；续跑显式指向上一次 | 「任务」= response 链；续跑靠 id |
| **OpenHands** | EventStream：Action / Observation 成对 | Observation 带 `cause` = 哪个 Action 引起的 | 因果 id 一等字段；UI 只是 fold |
| **Vercel AI SDK** | 一条 UIMessage = 有序 `parts[]`，每个 part 有状态机 | 增量写进 part，不拆消息 | 渲染单位是 part，不是消息类型 |

**共同规律**：三段身份（session → turn → item/part）、因果 id 不猜、事件流是真相源、后台工作是「活动」不是「工具」、操作绑稳定 id。

---

## 7. 结论与下一步

- 「3 步」的直接原因：**进程生命周期事件被当成工具步骤**（2 个伪工具 + 1 个真 install）。
- 两块样式不同的原因：**没有任务实体，前端按消息分组**，每块按各自形状选标题 / footer。
- 治本不是「按用户消息合并」，而是 **turn + episode 两级模型 + 单一事件流投影**。

建议顺序：

1. **P1 止血**（独立可上）：进程事件只更新原工具、不再产生伪步骤；删除 `scheduleBackgroundSummary` 的假 prompt；修外部 `Completed` 的 usage/duration；`hidden` 不渲染；WorkLog 只数自己的步。
2. **P2** 单一投影器（删多套 history 折叠）。
3. **P3** 前端 Episode 视图 + 真增量。
4. **P4** 跨 provider / 编排。

验收（用户 30 秒可试）：

| 动作 | 期望 |
|---|---|
| 后台构建 → 完成后继续装 | 一个气泡、一条操作栏、步骤数 = 真实动作数 |
| 后台还在跑时发新话 | 完成后的回复接回原任务，不挂到新话 |
| 杀掉 App 重进 | 排版与实时完全一致 |

---

## 附录 A：复现与证据

```bash
# Hermes 原始行
sqlite3 ~/.hermes/state.db \
  "select id,role,display_kind,length(tool_calls),substr(content,1,40) from messages
   where session_id='local-c3552b52…' and id between 43820 and 43835 order by id;"

# 节点事件序列
sqlite3 ~/.hermes/studiolo-node/session_events.db \
  "select seq,type,turn_id,json_extract(payload,'$.callId') from session_events
   where session_id='local-c3552b52…' and seq between 94370 and 94495 order by seq;"

# 前端工具合并与渲染
node --experimental-strip-types tests/worklog-grouping.test.mjs
npm run test:fleet
npx vue-tsc --noEmit
```

## 附录 B：本次相关提交

- `4be774c` feat(universe): 光弹改回两段接力 + 回复光弹按回合结束触发去重（与本问题无关，仅说明分支状态）
