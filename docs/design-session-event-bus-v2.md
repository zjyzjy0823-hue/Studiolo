# 设计 v2 · 回合外消息推送（据 agy 复核修正）

> v1（`design-session-event-bus.md`）经独立复核（`review-agy-event-bus-2026-11-29.md`）发现 5 处实质错误，本文为修正版。
> 原则：**以 T3 Code / Orca 已验证的实现为参照**，不再凭协议方法名推断语义。

---

## 0. v1 错在哪（已逐条复核，全部成立）

| # | v1 的说法 | 实际情况 | 影响 |
|---|---|---|---|
| 1 | Codex `process/exited` 是 agent 后台命令退出通知 | 它是**客户端 `process/spawn` 的连接级通知**，schema 原文：*"Final exit notification for a `process/spawn` session"*，**没有 threadId/turnId**（`effect-codex-app-server/src/_generated/schema.gen.ts:49986`） | Codex 分支设计作废 |
| 2 | Codex 后台完成后会自己续写新回合 | **不会**。T3 明确注释 *"Codex does not wake a completed parent turn, leaving child results unread."*（`CodexAdapterV2.ts:7529`）；晚到的 `item/completed` 只更新**旧 turnId** 的工具卡 | 必须主动发新 `turn/start` 才能让 Codex 总结 |
| 3 | 我们"没有回合外出口"，所以只能轮询 | **已有**：`hermes_ws.py:517-521` 在无 turn 时调 `on_session_event`，`daemon.py:400-487` 转发。真正的缺口是 ①`hermes_ws.py:589` 传了 `lazy=True`（冷恢复不启通知线程）②旁路转发**没写进 `session_events` 日志**，所以重连补不回来 | 修复面比 v1 小得多 |
| 4 | Hermes 只有一套协议 | **两套**：legacy `hermes serve`（`session.activate` 存在）与 canonical `hermes gateway`（**没有 `session.activate`**，`gateway/session_controls.py` 仅剩注释）；canonical 的 `session.events.since` **必须带 `replay_epoch`**，否则恒返回 `truncated=true`；`epoch` 不只进程重启变化，会话缓存淘汰也会转 | v1 的接入代码会在 canonical 下直接报错 |
| 5 | OpenCode v1 `/event` 是全局流且带 `durable.seq` | v1 `/event` 按 `?directory`/`?workspace` 过滤（全局是 `/global/event`），**v1 `Event` 无 `durable`**；只有 v2 的 `session.status`/`SessionNext*` 等 schema 带 `durable.seq`；v2 另有单会话持久流 `/api/session/{id}/event?after=` | v1 断线不能按 seq 补 |
| 6 | agy 用 1.5s debounce 收尾（"T3 同款"） | T3 对 agy 用 **`replyEndsWithUsageUpdate: true`**（等 `usage_update` 收尾），兜底 debounce 3s、open-reply 2m、后台命令 30m；Orca 用 **20s / 120s 两档**且**等审批时暂停** | 1.5s 会把正常思考停顿切碎 |

---

## 1. 修正后的总体架构

```
上游常驻通道
   │  事件（回合内 + 回合外，一律进同一入口）
   ▼
Adapter（只产标准内部事件，不再自己判断归属）
   │
   ▼
SessionBus（按 provider+session）
   ├─ ① 事务落盘：写进现有 STUDIOLO_SESSION_EVENTS 的 SQLite（epoch, seq++）
   ├─ ② 先订后查：先挂 PubSub 订阅，再读 SQLite，避免漏帧
   ├─ ③ RunRouter：唯一归属判定（禁止旁路直发 WS）
   └─ ④ ContinuationCoordinator（双模）
```

与 v1 的差别：
- **复用现有 `session_events` 存储**，不新造内存总线；所有帧（含回合外）必须落盘，才能让多端的 `session.snapshot` / `events.since` 闭环。
- **归属只在 RunRouter 一处判定**，适配器不再各自 `turn is None → return`。
- **continuation 分两种投递**（抄 T3 `ProviderContinuationRequests`）：

| 模式 | 用于 | 行为 |
|---|---|---|
| `adapter_buffered` | 会自己醒来的上游：Hermes / OpenCode / agy / Claude | 适配器缓存回合外帧，满足条件时开一个 continuation run，**不向上游发 prompt**，直接回放缓存帧 |
| `message_text` | 不会自唤醒的上游：**Codex** | 节点主动发一条唤醒文本（新 `turn/start`），让 Codex 产出一个真正的回合 |

---

## 2. 每家的正确接法

### 2.1 Hermes（两套协议必须分开写）

**legacy `hermes serve`**
- 保留现有 `on_session_event` 旁路，但改成走 `SessionBus` → 落盘 → 广播。
- `session.resume` **不要传 `lazy=True`**（`hermes_ws.py:589` 当前就是这么传的）——`lazy` 会话不启后台通知线程，后台完成永远收不到。
- 归属：legacy 事件帧**没有 `admission_id`**（`prompt_turn.py` 不打这个字段），只能用「单活回合槽 + `message.start`/`message.complete`」判定，不能按 admission 匹配。
- 重连：无 canonical 时用 transcript 对账（legacy 的 `session.events.since` 可用，但 epoch 语义弱）。

**canonical `hermes gateway`**
- **不调 `session.activate`**（不存在，且 legacy fallback 白名单不含 `session.*` 写入类 → `-32601`）。
- 用 `session.resume` + `session.events.since(sid, last_seen, replay_epoch=...)`；`replay_epoch` 取帧里的 `params.replay_epoch`（`gateway/session_events.py:81,86,100,137`）。
- `epoch` 变化（缓存淘汰/释放/重启）→ 直接走 snapshot，不要续用游标。
- 归属：`(admission_id, execution_generation)`。

### 2.2 Codex（不会自唤醒，必须主动唤醒）

```
_on_notification:
  item/* + turnId 命中 activeRun  → 正常流式
  item/* + turnId 命中 settledRuns → **原地更新旧工具卡**（不新开气泡）
  turn/completed → 关闭 run；若仍有后台工具，把 callId 记进 settledRuns 继续监听
  process/exited → **忽略**（它是客户端 process/spawn 的，跟 agent 无关）
后台完成且产品需要总结:
  → 走 message_text：节点发一条 `turn/start`（"后台命令 X 已完成，请继续"）
孤儿对账:
  thread/backgroundTerminals/list
```

### 2.3 OpenCode

| 代际 | 流 | 游标 | 断线 |
|---|---|---|---|
| v2 | 优先 `/api/session/{id}/event?after=seq`（单会话持久流）；或常驻 `/api/event` 按 `sessionID` 分发 | `durable.seq`（仅 `session.status` / `SessionNext*` 等带） | 按 `after=seq` 续 |
| v1 | `/global/event`（真正的全局流；`/event` 是目录作用域） | **无 seq** | 断线后 `session.snapshot` 全量对账，不能按 seq 增量 |

终态：`session.idle`（v1）/ `session.status==idle`（v2）。

### 2.4 agy（ACP）

```
_on_acp_update:
  turn 存在        → 正常流式
  turn 不存在      → 开 CONTINUATION（前提：实质更新，且不在 Stop 保护窗内）
收尾:
  1) 首选：等 usage_update（T3 的 replyEndsWithUsageUpdate）
  2) 兜底：两档静默 —— 无运行中工具 20s / 有运行中工具 120s（Orca 实测值）
  3) 等待审批/表单时**暂停计时**
  4) Stop 后 5s 保护窗，丢弃尾帧
  5) 30 分钟硬超时：仍运行的工具降级为后台任务
```

---

## 3. 状态机（每会话）

| 状态 | 进入 | 退出 |
|---|---|---|
| `IDLE` | 初始 / run 结算 | 收到新用户 prompt，或收到实质回合外更新 |
| `ACTIVE_PROMPT(runId)` | 用户发 prompt | 显式终态；若仍有运行中工具 → `settledRuns` 保留监听 |
| `CONTINUATION(runId)` | IDLE 下收到实质更新（非 Stop 保护窗） | 各家终态规则；或用户发新 prompt / Stop |

`settledRuns`：已终态但后台工具未完成的 run 映射，用于把晚到更新贴回原卡片，防止串台。

---

## 4. 多端与背压（抄 T3 / Orca）

- 节点是唯一上游连接，**服务端扇出**；每个订阅者有独立有界队列（T3: 16384 帧 / 4 MiB；Orca: 独立 delivery lane）。
- 50ms 合并高频 delta（T3 `ThreadLiveEventCoalescer`）。
- 慢客户端只断自己 → 按游标重连补，不阻塞总线。
- 移动端通知：continuation `Completed` 时触发（T3 的 `AgentAwarenessRelay` 同思路）。

---

## 5. 删除清单（与 v1 相同）

`_poll_idle_transcripts` / `_idle_transcript_watcher` / `IdleTranscript` / 各适配器 `fetch_transcript` / 前端 `idle:true` 特判。

---

## 6. 实施顺序（修正版）

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0（先做，1 个改动）** | `hermes_ws.py:589` 去掉 `lazy=True`；`_on_external_session_event` 的帧写进 `session_events` 日志 | 真机：Hermes 后台任务完成后不轮询也能收到；重连 `events.since` 能补回来 |
| **P1** | `SessionBus` + `RunRouter` 单一入口；删除轮询 | 全量测试 + 上条不回归 |
| **P2** | agy：CONTINUATION + usage_update 收尾 + 20s/120s（审批暂停） | 真机 agy 回合外帧正确归属、不切碎 |
| **P3** | Codex：settledRuns 原地更新 + `message_text` 主动唤醒 | 后台命令完成后：工具卡更新正确；需要总结时才起新回合 |
| **P4** | OpenCode：v2 单会话持久流 / v1 `/global/event` + snapshot 对账 | 多会话不串线；断线补齐 |
| **P5** | 前端 continuation 渲染 + 通知 + 删除 `idle` 特判 | 三端真机 |

P0 是**独立的真 bug 修复**，不必等架构改造：`lazy=True` 现在就在吞掉 Hermes 的后台通知。
