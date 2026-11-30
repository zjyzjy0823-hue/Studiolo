# Studiolo 协作架构地基方案

> 日期：2026-11-30 ｜ 状态：**待裁决，未开工**
> 来源：agy（gemini-4-neon-high）独立设计 + riri 逐条复核
> 关联：`design-session-event-bus-v2.md`、`analysis-send-receipt-mismatch.md`、`eval-canonical-gateway.md`

---

## 0. 一页纸摘要

**要解决的问题**：现在的协同是「会话为中心 + Core 纯内存转发 + 节点状态全在内存」。这个形状能支撑"一台机器上一个 agent 聊天"，但支撑不了跨节点编排、同仓多 agent 并行、离线历史、多人共享。

**改成什么样（三句话）**：

1. **Core 从"透明中继"升级为「零正文命令账本 + 编排投影」**——只记"谁让谁干什么"（意图 + 幂等键），不记"干了什么"（正文）。
2. **节点引入 `CommandBus` + `SessionBus` 双总线，副作用与审批落盘**——重启能接着干，不再靠内存 Future。
3. **全链路只保留一套 `(epoch, seq)`**，删掉平行的第二套计数。

**分几步**：5 个阶段，每阶段可独立上线、可回滚。

**两个待裁决**（见第 6 节）：`runs/turns` 的真相源在 Core 还是节点；「零正文」是硬约束还是可为离线体验放宽。

---

## 1. 现状与问题清单

| # | 问题 | 证据（`文件:行号`） | 影响 | 复核 |
|---|---|---|---|---|
| 1 | 两套不等价的序号同时在跑 | 前端流游标来自 `daemon.py:842-843`（`SessionStream.append`）；事件日志 seq 来自 `session_events.py` | 客户端拿错游标，重连永远补不上 | ✅ 已复核 |
| 2 | 节点占坑早于可用性校验（假幂等） | `daemon.py:2290` claim → `:2292` 才判会话忙 → `:2305` 建 checkpoint → 之后才 send | 任何失败都会永久烧掉该 commandId，同 ID 重试被静默 `DuplicateIgnored` | ✅ 已复核 |
| 3 | 幂等状态不持久 | Core 内存 `_seen_requests` + `MAX_DEDUP_KEYS=2048`（`hub.py:16,443-461`）；节点 16384 条截断表（`daemon.py:946-959`） | Core 重启即清空；超出容量即失效 | ✅ 已复核 |
| 4 | 审批/副作用全在内存 | `_pending_approvals` 为 Future + `asyncio.wait_for(fut, timeout=300)`（`daemon.py:972-990`） | 节点重启丢审批；跨重启无法决议 | ✅ 已复核 |
| 5 | 编排对象缺位 | `agent_tasks` 绑死旧 `agents` 表，且 claim 条件 `current_task_id.is_(None)` 锁死单 agent 并发=1（`api/agents/routes.py:349`） | 无法表达并行/依赖/Gate | ✅ 已复核 |
| 6 | `/inbox/preview` 用节点自报白名单门控 Core 读盘 | 白名单来自节点 Hello（`routes.py:652`），后缀含 `.txt/.json/.log/.md`（`media_policy.py`），敏感目录不含 `~/.hermes` | 已注册用户 + 自建节点可读 Core 宿主机任意文本文件 | ✅ 已复核（线上 `ALLOW_REGISTRATION=false`，门槛=已有账号） |
| 7 | epoch 同步模式默认不可用 | `sessionSync.ts` `readSyncMode()` 默认 `legacy`；epoch 分支 `append` 直接 throw（`fleet.ts:4000`） | 增量同步能力闲置 | ✅ 已复核 |
| 8 | Core 断线即丢命令 | `FleetRelayHub` 纯内存（`hub.py:173-184`） | 节点离线期间无法排队/重投 | ✅ 已复核 |
| 9 | 审计落本地文本 | `audit.py:14-68` | 多租户下不可查询、不可保留 | ○ 未复核 |
| 10 | 无移动端后台推送通道 | agy 报"未找到" | 手机锁屏收不到 Gate 通知 | ○ 未复核 |

---

## 2. 目标架构

### 2.1 权威边界表

| 数据类别 | 真相源（SoT） | 只做投影 | 允许丢失 |
|---|---|---|---|
| 会话正文 | **AgentNode**（SQLite 事件流 + Provider 本地存储） | Client 本地缓存；Core 仅存可选 E2EE 快照密文 | Core WS 队列、Client 缓存 |
| 会话事件 | **AgentNode** `session_events`（持久化 `(epoch, seq)`） | Client 增量视图 | Core 实时转发帧（可按游标补齐） |
| 命令 | **Core** `fleet_commands`（意图 + 幂等，零正文）+ Node `node_command_receipts`（执行收据） | Client 发件箱 UI | WS 瞬时重发帧 |
| 副作用 | **AgentNode** 宿主 OS/Git + `node_effects` 台账 | Core 不可变摘要（`git_ref` / 退出码） | 无（活动 worktree/checkpoint 不可丢） |
| 附件 | `encrypted_blobs` 密文仓储 + 节点工作区副本 | Client 下载缓存 | 临时过期分块 |
| 元数据 | **Core** PostgreSQL（租户/成员/节点/会话目录/配额/审计/推送） | Node 本地只读配置 | 节点在线心跳瞬态 |
| 编排状态 | **Core** PostgreSQL（Run/Task/Dispatch/Gate） | Node Worker 租约态、Client 看板 | 无 |

### 2.2 三条原则

1. **意图与事实分离**：Core 只对"有人要求做某事"负责；"这件事做成了没有"以节点台账为准，Core 只存不可篡改的摘要。
2. **路径边界只由本地裁决**：任何"能不能读这个文件"的判断，必须由目标机器自己的静态配置决定，**不接受对端上报**。
3. **一套序号**：同一会话只有一条单调序列；需要多套语义时用不同的表，不用不同的计数器。

---

## 3. 数据模型

### 3.1 Core（PostgreSQL）

| 表 | 关键列 | 索引 / 约束 | 生命周期 |
|---|---|---|---|
| `workspace_members` | workspace_id, user_id, role, created_at | `PK(workspace_id, user_id)` | 永久 |
| `fleet_commands` | id, workspace_id, actor_id, target_node_id, session_id, kind, idempotency_key, payload_sha256, payload_blob_id, dispatch_id, state, reject_code, created_at, expires_at | `UQ(workspace_id, idempotency_key)`、`IX(target_node_id, state, created_at)` | 7 天归档 |
| `session_directory` | workspace_id, node_id, provider, session_id, project_key, title_ciphertext, head_epoch, head_seq, snapshot_blob_id, archived_at, updated_at | `PK(workspace_id, node_id, provider, session_id)`、`IX(workspace_id, updated_at)` | 随会话 |
| `orch_runs` / `orch_tasks` / `orch_dispatches` / `orch_gates` | 见第 4 节 | `IX(workspace_id, status)`、`IX(node_id, lease_expires_at)`、`IX(run_id, status)` | 30–90 天冷归档 |
| `quota_policies` / `usage_ledger` / `audit_events` / `push_subscriptions` | — | — | 按策略 |

**硬约束**：`fleet_commands` 严禁存明文 prompt。在线直推；离线/后台编排的正文一律走 E2EE `payload_blob_id`。

### 3.2 AgentNode（SQLite WAL）

| 表 | 关键列 | 索引 | 生命周期 |
|---|---|---|---|
| `session_heads` | session_id PK, provider, epoch, last_seq, status, updated_at | — | 永久 |
| `session_events` | session_id, epoch, seq, turn_id, command_id, dispatch_id, participant_id, type, payload, at | `PK(session_id, epoch, seq)`、`IX(dispatch_id, seq)` | 窗口压缩归档，保留摘要与 head |
| `node_command_receipts` | command_id PK, session_id, kind, payload_hash, phase, result_json, event_seq, updated_at | `IX(updated_at)` | 30 天 |
| `node_effects` | effect_id PK, command_id, dispatch_id, kind, target_ref, before_ref, after_ref, state, created_at | `IX(dispatch_id, state)` | 随 worktree 回收 |
| `node_worktrees` | worktree_id PK, repo_root, path, branch, dispatch_id, session_id, state, created_at | `IX(dispatch_id)` | 随 worktree 回收 |
| `node_approvals` | gate_id PK, call_id, dispatch_id, session_id, risk, command_summary, state, decision, updated_at | `IX(state, updated_at)` | 90 天 |

### 3.3 三项核心机制

**① 命令与副作用分离**——固定三段式：

```
Command(意图) → Effect(预写 node_effects.prepared → 执行 → committed) → Event(同事务提交事实)
```

崩溃重启扫描 `prepared` 项做对账/清理。替换 `daemon.py:2290` 的"先占坑后校验"。

**② seq/epoch 统一**：

- 删除 `SessionStream.sequence`（`daemon.py:122-140`），全链路只认 `session_heads` 的 `epoch` 与 `EventStore` 的 `seq`。
- **正常重启延续原 epoch**（根治 `session_events.py:46` 每进程换 UUID）；仅日志损坏/硬截断时 `epoch + 1`。
- 外发 WS 帧强制 write-ahead：**先落 SQLite 再发帧**。

**③ 幂等键持久化**：

- 废除 Core 内存 `_seen_requests` 与节点 16384 截断表。
- Core 用 `UQ(workspace_id, idempotency_key)` 保证受理幂等。
- Node **先做策略/busy preflight，通过后再落 `running`**；会话忙且不可 steer 时返回**可重试拒绝**，不烧毁幂等槽。

---

## 4. 编排对象

| 对象 | 映射到 Studiolo 实体 | 职责 |
|---|---|---|
| **Run** | `workspace + initiator + project_key + budget` | 一次跨节点/多步骤目标，持有 DAG 与总预算 |
| **Task** | Run 内逻辑节点（`depends_on`、目标 provider、隔离策略） | 可独立重试的业务工作单元 |
| **Dispatch** | `node_id + provider + session_id + worktree_id + lease_expires_at` | Core 分派的一次执行尝试；同仓并行独占 `.studiolo-worktrees/<dispatch_id>` |
| **Worker** | Node 本地执行槽（适配器进程 + session 锁 + 心跳续租） | 承载单 Dispatch；**单节点多 Worker 并行**，破除 `routes.py:349` 并发=1 |
| **Gate** | 统一收口 `PermissionRequest`、`FormRequest`、`worktree.merge` 验收 | 持久化人工/规则门禁，触发推送，支持跨重启决议 |

```text
Run:      draft → running ⇄ waiting_gate → succeeded | failed | canceled
Task:     pending → ready → dispatched ⇄ waiting_gate → verifying → succeeded | failed | canceled
Dispatch: leased → running ⇄ waiting_gate → reported_done | lease_lost | failed | canceled
Gate:     open → approved | denied | expired
```

**完成权归属：Core 编排器（唯一）。** 节点只有"证据报告权"（提交 `turn.ended`、`git_ref`、测试摘要，把 Dispatch 置 `reported_done`）。Core 校验租约未过期、关联 Gate 全 `approved`、`verifying` 通过后，才在事务中把 Task 置 `succeeded` 并解锁下游。

---

## 5. 迁移五阶段

| # | 阶段 | 主要工作 | 验收 | 可删旧代码 | 回滚 |
|---|---|---|---|---|---|
| **1** | 事件序统一 + 安全止血 | `session_heads` 持久化 epoch；WS 帧改带 `(epoch, seq)` 并兼容旧端 `sequence`；修"判忙早于占坑"；`/inbox/preview` 改 Core 配置白名单且 Core 模式默认关 | 三个缺陷各自有回归用例；旧客户端不崩 | `routes.py:124-193`、`daemon.py:122-141` | 回退二进制 |
| **2** | 客户端真增量 + 离线 E2EE 快照 | 实现 `fleet.ts` `append` 增量合并（替换 `:4000` throw）；`readSyncMode()` 默认切 epoch；节点定时上传加密快照 | 断网重连不丢帧、不重复 | `SessionStreamReplay` 分支 | 能力协商 + `syncMode=legacy` |
| **3** | Node 双总线 + 落盘 | 拆 `daemon.py`（2629 行）为 `CommandBus`/`SessionBus`；落盘 4 张新表 | 强杀节点重启后审批/副作用可恢复 | `chat_commands`、内存审批/worktree/checkpoint | 回退 Node 二进制 |
| **4** | Core 命令账本 + RBAC + 审计/配额/推送 | 上线 `fleet_commands`、`workspace_members`、`audit_events`、`quota_policies`、`push_subscriptions`；鉴权迁离 `get_personal_workspace` | 节点离线期间命令可排队；跨用户不可见 | `_seen_requests`、文本审计 | 旁路账本，回落个人空间 |
| **5** | 编排引擎 + 旧 Agents 退场 | Core 上线 DAG/Lease/Gate 调度；Node 上线多 Worker 与 dispatch 级 worktree 隔离 | 一个 Run 跨 2 节点 3 Task 全绿 | `models.py:212-293`、`api/agents/routes.py`、`services/agent_tasks.py` | 关闭编排开关，回落单会话 |

**阶段 1 是唯一"现在就该做"的**：一份工作量同时消掉问题 1/2/6，且回滚只需回退二进制。

---

## 6. 待裁决（必须先定，否则方案形状会变）

### 6.1 `runs/turns` 的真相源在 Core 还是节点？

agy 两轮给出相反答案：

- 第一轮（评审）：编排对象真相应在**节点侧** `session_events.db` 的 `runs/turns` 投影表，理由是"真相在执行侧"。
- 第二轮（设计）：编排状态真相源 = **Core PostgreSQL**，节点只有租约态。

**可能的调和**（待 agy 裁决，不由本文件拍板）：
- **跨节点的** Run/Task/Dispatch/Gate → Core（因为要跨机器仲裁）
- **单会话的** turn 记录 → 节点（因为它只是事件的另一种切法）

若按此调和，则第 3.2 节的 `session_events` 需要增加 `turn` 级索引，且 Core 的 `orch_dispatches` **不得**复制 turn 内容，只存 `turn_id` 引用 + 摘要。

### 6.2 「零正文」是硬约束还是可放宽？

- **硬约束**（本文件按此设计）：Core 永远不存明文正文；离线历史走 E2EE 快照密文。
- **可放宽**：Core 存明文摘要，换取离线搜索/跨端秒开，但会改变威胁模型与产品承诺。

这一条由产品决定，不由架构决定。

---

## 7. riri 的修正（对 agy 方案的 3 处调整）

**① `/inbox/preview` 不要一刀切停用**

原方案写"停用改走密文附件"。但这是排查附件问题的唯一入口，且 local 模式（`127.0.0.1:17800`）无多租户风险。

改为：**Core 模式默认关闭 + 显式环境变量开启 + 白名单改由 Core 侧配置（不接受节点自报）+ local 模式保留**。

**② 补充"编排读模型"，agy 漏了**

整份方案定义了 Core 的调度、Gate、推送，但没定义**一个 Run 的进度如何投影给客户端、多端如何一致**。这会是阶段 5 的真正难点，建议提前到阶段 4 与命令账本一起设计（否则阶段 5 会被迫返工）。

**③ 阶段排序微调**

agy 把"客户端增量"放阶段 2。建议把 **`/inbox/preview` 止血单独拎出来，作为阶段 0（今天就能做，半天）**，不与事件序改造捆在一起——安全修复不该等架构改造。

---

## 8. 不要抄 T3 Code / Orca 的四件事

1. **不要抄中心化明文会话库**：它们是单机桌面应用，daemon 与 UI 同机，全量对话/diff 明文落本地 SQLite 供搜索。本项目是多租户公网 Core + 零正文承诺（`hub.py:1`），照搬直接违背安全边界。
2. **不要抄"连接即状态"的本地 RPC 与内存审批**：本地应用假设低延迟无分区；本项目跨公网 WSS 与休眠移动端，必须用 Core 持久化命令/租约/Gate + 离线推送。
3. **不要抄信任对端上报路径的宿主机读盘**：单机工具客户端与服务端同权限；多租户 Core 绝不可信任节点自报 `allowedRoots`（前车之鉴 `routes.py:151,652`）。
4. **不要抄前后端同版本强耦合**：本地打包软件无需兼容滞后端；本项目存在多端多宿主机异步升级，必须坚持 `serverCapabilities` 协商（`hub.py:165-171`）。

**可以抄的**：worktree 作为隔离原语、事件日志 + 快照投影、command/effect 分离、Gate 阻塞语义、订阅者独立有界队列与 delta 合并。

---

## 9. 代价与风险（诚实版）

| 项 | 说明 |
|---|---|
| **核心代价** | Core 从无状态变**有状态控制面**：要备份、要迁移、要处理"Core 挂了命令还在不在" |
| **最大工程量** | 阶段 3：拆 2629 行的 `daemon.py`，风险最高（8 个适配器都要过一遍） |
| **最难熬的窗口** | 阶段 2–3：新旧两套并存，双写/双读期最容易出事故 |
| **回滚成本** | 阶段 1/3/5 是回退二进制或开关，低；阶段 4 有 DB 迁移，需要 down migration |
| **测试面** | 每个阶段都要覆盖"旧客户端 + 新 Core"与"新客户端 + 旧节点"四象限 |
| **收益** | 问题 1/2/3/4/5/6/8 一次性消掉；后续所有编排类功能不再需要改协议 |

---

## 10. 附录：复核记录

| 引用 | 结论 |
|---|---|
| `hub.py:1` 零正文注释、`MAX_DEDUP_KEYS=2048` | ✅ 属实 |
| `hub.py:443-461` `_begin_forward`/`_finish_forward` | ✅ 属实（Core 仅在投递成功时记 key） |
| `hub.py:165-171` `serverCapabilities` 协商 | ✅ 属实 |
| `daemon.py:842-843` 打 sequence | ✅ 属实（agy 指出的原 670 为误） |
| `daemon.py:946-959` `chat_commands` 16384 | ✅ 属实 |
| `daemon.py:2290` 占坑早于 `:2292` 判忙 | ✅ 属实 |
| `daemon.py:972-990` 内存 Future + 300s | ✅ 属实 |
| `daemon.py` 2629 行 | ✅ 属实 |
| `session_events.py:46` 每进程新 epoch | ✅ 属实 |
| `routes.py:151/652` 自报白名单 | ✅ 属实 |
| `media_policy.py` 后缀含 txt/json/log/md | ✅ 属实 |
| `models.py:439-448` `current_revision` | ✅ 属实 |
| `models.py:661-662` e2ee 不落明文标题 | ✅ 属实 |
| `models.py:799-800` `space_changes` 不进 Sync v3 | ✅ 属实 |
| `api/agents/routes.py:349` 单 agent 并发=1 | ✅ 属实 |
| `audit.py:14-68` 文本审计 | ○ 未复核 |
| "无移动端推送" | ○ 未复核 |
