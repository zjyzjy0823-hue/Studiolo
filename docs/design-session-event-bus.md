# 设计 · 会话级事件总线（替代空闲轮询）

> 目标：所有 provider 的"回合外消息"走上游原生推送，实时、不丢、可重连补齐；**删除轮询与 `fetch_transcript`**，不做双路径兜底。
> 依据：Hermes / Codex / OpenCode / agy 四家上游源码与本仓代码核对（行号为 2026-11-29 当天）。

---

## 0. 结论

**把「run 的生命周期」从「传输的生命周期」里拆出来。**

现在的错误不是"选了轮询"，而是把事件出口（`emit`）绑在了 `send_prompt` 的调用栈上：回合结束 → 回调销毁 → 后面到来的事件无处可去，只能靠轮询去翻历史。

四家上游**都能在回合外推事件**，且三家带原生序号（Hermes `seq`、OpenCode `durable.seq`、Codex `item id`），所以正确做法是：

```
传输/会话：常驻，直到显式关闭
   └── SessionStream（会话级事件总线，带 epoch+seq 游标）
         ├── 当前 run 存在 → 事件归属该 run（流式）
         └── 没有 run      → 自动开一个 continuation run（T3 的 post-settle 思路）
```

轮询、`fetch_transcript`、前端的 `idle: true` 特判全部删除。

---

## 1. 上游事实（可核对的证据）

### 1.1 Hermes（`hermes serve` / gateway WS）

| 事实 | 证据 |
|---|---|
| 事件按 **session 路由**，与哪个请求触发无关 | `tui_gateway/server.py:566` 注释：*"event frames with a session id → that session's transport (async events reach the owner even from threads with no contextvar binding)"* |
| 会话可以"挂上去"收事件 | `methods_session.py:1152` `session.activate`：*"Attach the frontend to a live TUI session"*，内部 `_rebind_live_transport(sid, session, current_transport())` |
| 每条事件带**单调 seq + 重放环** | `tui_gateway/event_replay.py` 头注释；`server.py:571` |
| 断线可按游标补 | `methods_session.py:2309` `session.events.since(sid, last_seen)` → `{events, latest_seq, truncated}` |
| 进程重启后 seq 会归零 | `event_replay.py:_REPLAY_EPOCH`（uuid），客户端靠 epoch 发现重置 |
| 重放有上限 | `_REPLAY_BUFFER_MAX = 512` 条 / 4 MiB / 会话；超了 `truncated=true` → 必须重拉历史 |
| 回调按 sid 注册，后台任务完成也会产出事件 | `tui_gateway/agent_callbacks.py:141` `_agent_cbs(sid)`、`:189` `interim_assistant_callback` |

→ **结论：Hermes 不只是"能推"，它连"断线补洞"都做好了（seq + epoch + truncated）。我们只需要常驻 attach，然后按 seq 消费。**

### 1.2 Codex（`codex app-server`）

| 事实 | 证据 |
|---|---|
| 进程常驻，通知随时来 | `adapters/codex.py:274 _ensure_proc()`；`_on_notification`（`:832`） |
| 后台进程有独立通知 | 协议 fixture（`tests/fixtures/codex/protocol.json`）含 `process/exited`、`process/outputDelta` |
| 回合与条目的终态 | `turn/completed`、`turn/started`、`item/started`、`item/completed`、`thread/status/changed` |
| 我们没有出口 | `codex.py:869` `turn = self._turns.get(thread_id)`，无 turn 直接丢 |

→ 后台命令退出 → `process/exited` → agent 继续产出 `item/completed` / `turn/completed`。**这些通知在回合结束后仍会到达同一进程，只是被丢了。**

### 1.3 OpenCode（`opencode serve`）

| 事实 | 证据 |
|---|---|
| 事件是**全局** SSE，不限会话 | v1 `GET /event`、v2 `GET /api/event`（`adapters/opencode.py:1436`、`:1615`） |
| 事件带可信序号 | `durable.seq`（`:1648-1650`） |
| 空闲信号 | `session.idle`（`:1492`） |
| 我们的问题 | 两条 SSE 都是**在 `send_prompt` 内部打开、回合结束就关**（`async with stack` / `async with c.stream`） |

→ 改成**进程启动即常驻一条全局 SSE**，按 `sessionID` 分发；回合结束不再关闭。这比现在更省连接，也天然覆盖多会话。

### 1.4 Antigravity（`agy acp`）

| 事实 | 证据 |
|---|---|
| `session/update` 是常驻通知 | 本仓 `adapters/antigravity.py:647 _on_acp_update` |
| 回合外也会来（对 T3 是明确的） | T3 `packages/provider-acp-registry/src/server/adapter.ts`：*"Hermes replies on the root session when a background process it started exits; no prompt response follows, so the continuation ends on the deferred-finalize debounce"* —— 同一分支里 `isAntigravityCli || isHermes` |
| 没有原生 seq | ACP 无 `seq`，需要本地单调 id |
| 终态判定 | 回合内有 `stopReason`；continuation 没有 → **用静默 debounce**（T3 同款） |

---

## 2. 当前实现的三个耦合点

| # | 位置 | 问题 |
|---|---|---|
| 1 | `adapters/*.py` 的 `send_prompt(emit=...)` | emit 只在调用栈内有效，回合结束即销毁 |
| 2 | `hermes_ws.py:1300` `await turn.events.get()` + `:1305` `self._turns.pop` | 事件进**回合级队列**，消费者随回合消失 |
| 3 | `codex.py:869` / `antigravity.py:661` `turn is None → return` | 无 turn 的事件被**静默丢弃** |
| 4 | `src/stores/fleet.ts:2783` `frame.idle` 特判 | 前端为轮询打了补丁（整条消息 append），不是通用渲染路径 |
| 5 | `daemon.py:1021/2249` | 轮询器写死 `provider == "hermes"` |

---

## 3. 目标架构

### 3.1 组件

```
                 ┌─────────────── daemon ───────────────┐
 provider 事件 → │ SessionStream(provider, sessionId)   │ → 前端 WS 帧（广播给所有订阅者）
 (常驻连接)      │  ├─ epoch / lastSeq / lastFrameAt    │
                 │  ├─ RunRegistry: 当前 run 或 null     │
                 │  └─ 单调 localId（ACP 用）            │
                 └──────────────────────────────────────┘
                          │
                          ├─ 有 run → 归属该 run（TextDelta 等照旧）
                          └─ 无 run → 新建 continuation run：
                                Accepted(continuation=true, runId=cont-xxx)
                                … 上游帧 …
                                Completed / Failed（显式终态或静默 debounce）
```

### 3.2 适配器契约变更

```python
class AgentAdapter:
    async def open_session(...) -> dict          # 只建会话，不绑定事件出口
    async def attach_session(self, session_id: str, sink: FrameSink) -> None
        """把会话挂到一个常驻 sink 上；此后所有上游事件都投给它，与是否有 run 无关。"""
    async def detach_session(self, session_id: str) -> None
    async def send_prompt(self, *, session_id, text, request_id, ...) -> None
        """不再接收 emit；帧经 sink 发出，用 runId 标注归属。"""
```

- `FrameSink` 由 daemon 提供，内部就是 `SessionStream`。
- 旧签名 `emit=` 直接删除（不留兼容分支）。

### 3.3 run 归属规则（每家不同，必须写死而不是猜）

| provider | run 标识 | 归属判定 |
|---|---|---|
| Hermes | `admission_id` | 帧里 `admission_id == 我们的` → 当前 run；否则 continuation |
| Codex | `threadId + turnId` | `turn/started` 的 turnId 记录；`turn/completed` 关闭 |
| OpenCode | 无 turn id | 我们发出 prompt 到 `session.idle` 之间属于当前 run；之外 → continuation |
| agy | 无 | `session/prompt` 调用期间属于当前 run；之外 → continuation |

### 3.4 continuation run 的结束

| provider | 结束信号 |
|---|---|
| Hermes | 收到该 continuation 的 `message.complete` |
| Codex | `turn/completed` |
| OpenCode | `session.idle` |
| agy | **静默 debounce**（默认 1.5 s 无新帧即结束；T3 同款） |

---

## 4. 每家接法（具体到函数）

### 4.1 Hermes

```
open_session → session.resume(或 activate) 绑定 transport（现已有连接，补一次 activate）
attach_session → 记录 seq 起算点 latest_seq
_on_event(frame):
    seq = frame.seq; 若 seq <= lastSeq → 丢弃（幂等）
    按 admission_id 归属；无归属 → continuation
    更新 lastSeq
重连:
    session.events.since(sid, lastSeq)
      → truncated=false: 直接回放
      → truncated=true : 重新 session.snapshot + 历史
    epoch 变化 → 重置 lastSeq，重拉 snapshot
```

### 4.2 Codex

```
_on_notification(method, params):
    threadId = params.threadId
    process/exited          → 作为 continuation 帧（工具结果卡）
    item/*                  → 按 turnId 归属
    turn/completed          → 关闭当前 run；若之后又来 item/*，自动开 continuation
断线/重启:
    thread/resume(threadId)  + thread/items/list 按 item id 去重
```

### 4.3 OpenCode

```
启动 adapter 时：
    task = asyncio.create_task(_consume_global_events())   # 一条常驻 SSE
_consume_global_events():
    v2: GET /api/event      v1: GET /event
    async for evt in sse:
        sid = evt.properties.sessionID
        seq = durable.seq（有则用）
        stream(sid).feed(evt)
send_prompt 只负责 POST prompt_async，不再开流
断线:
    用 durable.seq 从 history?after=seq 补
```

### 4.4 agy（ACP）

```
_on_acp_update(update):
    sid = params.sessionId
    turn = runs.current(sid)
    if turn is None: turn = runs.start_continuation(sid)   # Accepted(continuation)
    emit 到 turn；刷新 lastFrameAt
    debounce 任务：1.5s 无新帧 → Completed(continuation)
重连:
    session/resume 拉状态；需要历史时 session/load 重放一次
```

---

## 5. 前端改动

| 位置 | 现在 | 改成 |
|---|---|---|
| `fleet.ts:2783` | `frame.idle` → 整条 append | 删除该分支；`continuation: true` 的 run 走标准消息流 |
| run 生命周期 | 以 requestId 对齐 outbox | `continuation` 帧**不参与** outbox 投递状态，只建消息 |
| 未读/提醒 | 无 | 会话不在前台时，continuation 的 `Completed` 触发一次通知（复用现有通知通道） |
| 去重 | `idle` 分支按 messageId 去重 | 统一按 `messageId`/`item id` 去重 |

---

## 6. 删除清单（不做兼容分支）

- `daemon._poll_idle_transcripts` / `_idle_transcript_watcher` / `IdleTranscript` / `IDLE_TRANSCRIPT_INTERVAL_SECONDS`
- 各适配器 `fetch_transcript`
- `daemon.py:1021` 的 `watch_idle`、`:2249` 的 `adapters.get("hermes")`
- `fleet.ts` 的 `idle` 特判
- 相关测试（`test_hermes_ws` 里 idle 轮询用例）替换为「推送 + 重放」用例

---

## 7. 实施阶段（每阶段独立可验收）

| 阶段 | 内容 | 验收（必须真机） |
|---|---|---|
| **P1** | 契约改造：`attach_session(sink)` + `SessionStream` + `RunRegistry`；Hermes 接上（activate + seq + continuation） | 让 Hermes 起后台任务，回合结束后**不发任何请求**能收到后续消息；杀掉 WS 重连后 `events.since` 补齐、无重复 |
| **P2** | agy 接上（回合外 update + debounce 收尾） | 真机 agy：跑一条长命令后回合结束，仍能收到后续 tool/message 帧；不误判成新回合 |
| **P3** | Codex 接上（`process/exited` + item/turn 归属） | 真机 codex：`sleep 30 && echo` 后台执行，回合结束后收到 process/item 事件 |
| **P4** | OpenCode 改全局 SSE | 一进程多会话同时收事件；A 会话跑着时 B 会话的事件不串；`session.idle` 正确收尾 |
| **P5** | 前端 continuation 渲染 + 通知 + 删除轮询与 `fetch_transcript` | 全链路：三家各一条后台任务，手机不打开会话也能收到通知；打开后消息完整、无重复 |

每阶段的 Codex brief 都要带：**先做一次真机探针**（打印原始帧），再实现，再跑全量门禁。

---

## 8. 风险与对策（不是"兜底"，是正确性问题）

| 风险 | 对策 |
|---|---|
| 重复投递（同一帧既进 run 又进 continuation） | 单一入口：适配器只调 `stream.feed()`，由 `RunRegistry` 决定归属；禁止并行 emit |
| 多端同时看同一会话 | 上游连接只有 node 一条；continuation 由 node 广播，客户端不各自连上游 |
| Hermes seq 重置（gateway 重启） | `epoch` 不匹配 → 重置游标 + 重拉 snapshot，而不是继续用旧 seq |
| Hermes 重放截断 | `truncated=true` → 走 `session.snapshot`，不要"尽力拼" |
| agy 无 seq | 本地 `localId` + 单进程单会话串行（已在 `_ensure_acp` 的锁内） |
| 常驻进程堆积 | 会话数量天然受 `allowed_roots` 与用户打开数限制；node 重启即释放。不做空闲回收（成本不是约束） |

---

## 9. 需要先实测确认的三件事（P1 开工前 30 分钟）

1. **Hermes 回合外推送**：开一个会话 → 让 agent 起后台任务 → 回合结束后观察 WS 是否继续收到 `message.delta`/`message.complete`（预期：会，因为 `write_json` 按 sid 路由）。
2. **Codex `process/exited` 时机**：回合结束后是否仍推 `process/exited` 与后续 `item/completed`（预期：是）。
3. **OpenCode 全局流独立性**：在不开 prompt 的情况下 `/api/event` 是否收到别的客户端触发的会话事件（预期：是，全局流）。

三项都通过 → 按 P1–P5 直接做，不再保留轮询。
