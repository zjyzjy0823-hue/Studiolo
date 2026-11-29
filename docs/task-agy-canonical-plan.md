# 任务（给 agy）：给出「切换 canonical 网关 + 修压缩缺口」的执行计划

你之前审出 12 条缺口、4 条 P0。现在需要你输出**可执行计划**（不是又一次评审），要求分阶段、每阶段有验收门槛、可回滚。

## 一、已核实的事实（我现场实测，可直接采信）

### 运行环境

| 项 | 值 |
|---|---|
| 桌面后端（legacy tui_gateway） | launchd `ai.riri.hermes-dashboard`，`http://127.0.0.1:9119`，节点当前连它；`_canonical=False` |
| canonical 网关 | launchd `ai.hermes.gateway` PID 665，`ws://127.0.0.1:49383/api/ws`，能力 `session-authority-v1`、`event-replay-v1`、`durable-admission-v1` |
| 节点 | Studiolo agent-node（Python），配置 `~/.hermes/studiolo-node/config.json`，hermes provider `serveUrl=http://127.0.0.1:9119` |

### 方法可用性（用 WS 实测）

表 1 · legacy 名称（桌面网关常用）

| 方法 | 9119 legacy | 49383 canonical |
|---|---|---|
| `session.transcript` | ❌ `-32601 unknown method` | ✅ 返回 `rows`（含 `row_kind`） |
| `session.history` | ⚠️ 4001/4000（需要先激活、且拒收 limit/order/include_compacted） | 未测 |
| `session.activate` / `session.open` | ✅（legacy 单活回合槽） | ❌ `-32601` |
| `POST /api/auth/ws-ticket`（dashboard token） | ✅ | ✅ 200 |
| 用桌面会话 id `20261129_010708_d74bb9` 调 transcript | ❌ | ✅ 成功（同一份 state.db） |
| canonical 会话 id 形态 | — | `local-<hash>`（LOCAL 平台） |

表 2 · **适配器实际使用的方法名**在 canonical 上的可用性（空参数探测，`-32601` 判不存在）

| 方法 | canonical |
|---|---|
| `session.resume` | ✅ |
| `prompt.submit` | ✅ |
| `session.steer` | ✅ |
| `session.interrupt` | ✅ |
| `session.transcript` | ✅ |
| `session.context_breakdown` | ✅ |
| `session.stats` | ✅ |
| `session.mutate` | ✅ |
| `session.events.since` | ✅ |
| `session.create` / `session.list` | ✅ |
| **`session.compress`** | ❌ 不存在（手动压缩） |
| **`session.usage`** | ❌ 不存在（上下文用量） |
| **`session.title`** | ❌ 不存在（重命名） |
| **`session.close`** | ❌ 不存在 |
| **`session.cwd.set`** | ❌ 不存在 |
| **`session.replay_gap`** | ❌ 不存在 |

> 结论：canonical 在**事件语义**上更强（transcript / events.since / admission），但**方法面更窄**：手动压缩、用量、重命名、关闭、cwd 都要另找等价方法或降级。计划必须据此评估，不能当成纯升级。


### 代码现状

- 适配器 `agent-node/agent_node/adapters/hermes_ws.py` 已有 `_canonical` 分支 12 处（历史/resume/epoch/admission/事件回放），S2 起就支持 `session.events.since` + `replay_epoch`。
- 压缩相关的 P0 缺口（你审的 #1/#2/#3/#4）尚未修。
- 前端 `src/stores/fleet.ts` 的 `contextCompacting` 只在 `Completed` 分支清除。

## 二、硬约束

1. 不改 `~/.hermes/hermes-agent` 源码、不改 Hermes 的 `config.yaml`。
2. 不引入任何轮询（只允许事件驱动的单次读取）。
3. 生产节点在此期间**不能长时间停摆**；切换必须能 1 分钟内回滚。
4. 桌面 Hermes 面板（9119）必须保持可用（不改它的行为）。
5. 无论 A 还是 C，缺口 #1（瞬态卡死）、#3（afterTokens 落盘回填）、#4（epoch 快照压缩行来源）都要修。

## 三、要你输出的计划（严格按这个结构）

### 1. 决策
明确选 A（切 49383）/ B（legacy 降级）/ C（探测+双轨）/ 混合，一句话理由。若选 A，必须回答：**如果 R4（压缩状态不推给 WS 客户端）成立，A 是否还值得**，以及退化方案是什么。

### 2. 阶段划分
每个阶段给出：目标、具体改动（文件:函数/配置键）、命令、验收标准（可执行的判断，不接受"看起来对"）、预计耗时、失败回滚动作。建议阶段顺序：
- P-0 隔离冒烟（起第二个节点实例，不动生产）
- P-1 修 #1/#3/#4（与 A/C 无关的公共部分）
- P-2 连接切换或降级落地
- P-3 观测与收尾（日志、指标、文档）

### 3. 冒烟矩阵
逐项列出要验的东西（流式输出、审批、插话、历史分页、切模型、取消、断线重连、**真实压缩**、旧会话续聊、并发同会话），每项写清**怎么验**（命令/RPC/界面操作）与**通过判据**。特别标明哪些项只能在 canonical 上验、哪些两边都要验。

### 4. 风险与兜底
按 R1–R5 逐条给：触发条件、观测信号、临时处置（回滚/降级/忽略）、是否阻塞上线。

### 5. 回滚剧本
一步步写，包含配置文件备份、命令、验证回滚成功的判据。

### 6. 时间与工作量
分成「必须做」「可以延后」两列，给出人时估计。

### 7. 未解问题
列出你无法从代码/我给的证据判断、必须实测才能定的点（例如 `prompt.send` 对旧会话 id 的行为）。

## 交付

Markdown，表格优先，不要复述背景，不要写"综上所述"。命令要能直接复制执行（路径写全）。
