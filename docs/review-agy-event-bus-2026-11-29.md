# 独立复核 · agy（Gemini-4-Neon, effort=high）对「会话级事件推送」结论的审查

> 复核对象：`docs/design-session-event-bus.md`（riri 版）
> 复核者：Antigravity CLI `agy acp` / `agyq -p`，模型 `gemini-4-neon`，思考档位 `high`
> 输入：本机 Hermes 源码、Studiolo 仓库、T3 Code（pingdotgg/t3code）与 Orca（stablyai/orca）稀疏检出
> 结论摘要：riri 版有 5 处实质错误（已在 `design-session-event-bus-v2.md` 修正）；T3/Orca 均不做 transcript 轮询

---

## 一、14 条判断的裁决

| # | 判断 | 裁决 | 证据（文件:行号） | 备注 |
|---|---|---|---|---|
| 1 | Hermes 事件帧按 session 路由（引 `tui_gateway/server.py` `write_json`） | 部分成立 | `hermes-agent/tui_gateway/server.py:567-584`；`tui_gateway/ws.py:377-410`；`gateway/run_api.py:97,523`；`gateway/session_events.py:75-112` | 仅独立 `hermes serve`（`session_authority=None`）走 `write_json`；`hermes gateway` 挂载 `/api/ws` 时走 `AuthorityConnection` → `SessionEvents.publish`（同样按会话路由，但完全绕开 `write_json`） |
| 2 | 客户端可用 `session.activate` 或 `session.resume` 把 transport 绑到已存在会话 | 部分成立 | `tui_gateway/methods_session.py:1044-1071,1152-1164`；`tui_gateway/session_transports.py:92-124`；`gateway/session_controls.py:224-288,704`；`tui_gateway/ws_legacy_fallback.py:32-36,60-61` | ① canonical 模式**没有 `session.activate`**（且 `ws_legacy_fallback` 禁止 `session.*` 回退 → `-32601`），只能用 `session.resume`；② legacy 下 `activate` 仅对内存已存活会话有效，且 `session.resume(..., lazy=True)` 不建 agent/不启后台通知线程（`methods_session.py:908-938`） |
| 3 | 每会话单调 `seq` + 有界重放环；`session.events.since(sid, last_seen)` 拿 `{events, latest_seq, truncated}`；进程重启用 `epoch` 区分 | 部分成立 | `tui_gateway/event_replay.py:26,30-36,72-123`；`tui_gateway/methods_session.py:2309-2323`；`gateway/session_controls.py:777-794`；`gateway/session_events.py:23,60-73,83-86,126-138` | legacy 成立；但 canonical 模式下：① `epoch` 是**每会话级**，缓存淘汰或 `release()` 也会旋转，不止进程重启；② `session.events.since` **必须带 `replay_epoch`**，只传 `(sid, last_seen)` 会因 `None != current_epoch` 恒返回 `events=[], truncated=True` |
| 4 | 因此 Hermes 后台任务结束后 agent 产出消息会推给已绑定客户端，不需要轮询 | 部分成立 | `tui_gateway/session_notifications.py:616-622,700-703,797-851`；`tui_gateway/session_registry.py:145`；`gateway/run_notifications.py:1565-1569`；`gateway/session_automation.py:605` | 活跃非 lazy 会话下确实实时推送；但存在边界：① legacy `lazy=True` 挂接无 poller 不触发续写；② `display.background_process_notifications: off` 只发 `status.update` 不起回合；③ 环溢出/被 orphan 回收后仍需 snapshot 重拉补洞 |
| 5 | 是否存在「仅提交 prompt 的连接/admission 才能收事件」的服务端限制（含 `admission_id` 过滤位置与多端模式） | 不成立 | `tui_gateway/server.py:582-583`；`tui_gateway/session_transports.py:92-124`；`tui_gateway/transport.py:143-325`；`gateway/session_events.py:16,79-80,101`；`tui_gateway/prompt_turn.py:429,785,1205`；`agent-node/agent_node/adapters/hermes_ws.py:1393-1403`；`tui_gateway/owner_forward.py:204` | **不存在**该服务端限制；多端绑定同一会话在双模式下均为**服务端广播**（`FanoutTransport` 每端独立有界队列 16384 帧/4 MiB）；`admission_id` 过滤在**客户端侧**，且 legacy `hermes serve` 根本不在事件帧上打 `admission_id` |
| 6 | Codex 后台进程结束时发 `process/exited`（及 `process/outputDelta`），回合结束后仍到达同一 app-server | 不成立 | `t3code/packages/effect-codex-app-server/src/_generated/schema.gen.ts:3005-3066`；`t3code/apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts:3216-3287,5321-5339,6109-6160` | **`process/exited` / `process/outputDelta` 是客户端 `process/spawn` 的连接级通知**（键为 `processHandle`，**无 `threadId`/`turnId`**），与 agent 后台命令无关！agent 后台命令实际走 `item/commandExecution/outputDelta` 与晚到 `item/completed`（归旧 `turnId`），且存在漏发 bug 需 `thread/backgroundTerminals/list` 对账 |
| 7 | Codex 的 `item/*`、`turn/completed`、`thread/status/changed` 足以在无活跃 turn 时归属「agent 自己继续产出」 | 不成立 | `t3code/apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts:5592-5639,6109-6156,7529-7564` | **Codex 回合结束后不会自动唤醒 agent 产出新回复**（`CodexAdapterV2.ts:7529` 明确注释 *"Codex does not wake a completed parent turn"*）。后台命令/子代理完成只发旧 `turnId` 的 `item/completed`，若要 agent 续写必须由客户端主动再发 `turn/start`（除 `/goal` 模式外） |
| 8 | Studiolo 在 `codex.py` 中 `_turns.get(thread_id)` 为空即 return，把回合外通知丢了 | 成立 | `agent-node/agent_node/adapters/codex.py:849-854,869-871` | 确实丢弃了回合外通知，但实际被丢的是晚到的 `item/commandExecution/outputDelta`、`item/completed` 及 `thread/status/changed`（不是 `process/exited`） |
| 9 | OpenCode `/event`（v1）与 `/api/event`（v2）是全局事件流，不绑定单会话/单次 prompt；事件带 `durable.seq` | 部分成立 | `agent-node/tests/fixtures/opencode/openapi.json`（`paths["/global/event"]`, `paths["/event"]`, `paths["/api/event"]`, `paths["/api/session/{sessionID}/event"]`, `schemas.Event`, `schemas.V2Event`）；`agent-node/agent_node/adapters/opencode.py:1436,1615,1648-1652` | 两处偏差：① v1 `/event` 是**目录/实例作用域**（带 `?directory`/`?workspace`），真正的全局流是 `/global/event`；v2 另有单会话游标重放流 `/api/session/{sessionID}/event?after=`；② **v1 `Event` 全量 0 个事件带 `durable.seq`**，仅 v2 `V2Event`（88/88）带 `durable.seq` |
| 10 | Studiolo 在 `opencode.py` 的 `send_prompt` 内开流、回合结束即关，回合外收不到 | 成立 | `agent-node/agent_node/adapters/opencode.py:1434-1436,1498-1503,1615-1627,1850-1856` | v1（`async with AsyncExitStack()`）和 v2（`async with c.stream`）均在 `send_prompt` 返回时关闭 SSE |
| 11 | Antigravity ACP 的 `session/update` 是常驻通知，回合结束后仍可能到达（T3 Code 明确处理） | 成立 | `agent-node/agent_node/adapters/antigravity.py:310-322,647-663`；`t3code/apps/server/src/orchestration-v2/Adapters/AntigravityAdapterV2.ts:256-268`；`t3code/packages/provider-acp-registry/src/server/adapter.ts:316-323`；`t3code/packages/provider-acp/src/server/adapter.ts:6562-6683,7082-7170` | T3 Code 和 Orca（`antigravity-dialect.ts:249`）都明确处理了回合后 `session/update`；Studiolo 在 `antigravity.py:661-663` 将无 `turn` 的帧直接丢弃 |
| 12 | ACP 没有原生序号，因此 continuation 的结束需要「静默 debounce」而不是显式终态 | 部分成立 | `t3code/apps/server/src/orchestration-v2/Adapters/AntigravityAdapterV2.ts:256-268`；`t3code/packages/provider-acp-registry/src/server/adapter.ts:279-281`；`t3code/packages/provider-acp/src/server/adapter.ts:170-172,744-748,6971-6977`；`orca/src/main/acp/journal/acp-agent-turn-quiet.ts:4-52` | ① 因果错误：缺终态是因 `stopReason` 绑在 `session/prompt` 响应上，与有无 `seq` 无关；② 对 `agy`，T3 Code **优先用 `replyEndsWithUsageUpdate: true` 等待 `usage_update` 收尾**而非 1.5s 短 debounce（其兜底 debounce 为 `3000ms`、open-reply 静默上限 `2m`、command hold `30m`）；Orca 两档静默为 `20s / 120s` 且审批时暂停 |
| 13 | 「拆离 run 与传输生命周期（会话级 sink + continuation）并删除轮询」是四家统一正解，且四家能力足以支撑 | 部分成立 | 见 #1–#12 全部证据及 `t3code/packages/provider-core/src/server/ProviderContinuationRequests.ts:15-35` | 架构方向成立（T3/Orca 均零 transcript 轮询），但**不能一套被动模型打通四家**：Codex 需区分「旧 run 晚到 item 更新」与「客户端主动 `message_text` 唤醒新回合」；Hermes 需兼容 canonical/legacy 双契约；OpenCode v1 无 `durable.seq`；agy 需 `usage_update` + 长静默 + 审批暂停 |
| 14 | 2s `fetch_transcript` 轮询在 Hermes 上不是最优，只是「不改事件路由」的保守选择 | 部分成立 | `agent-node/agent_node/adapters/hermes_ws.py:518-521,588-589,1021-1033`；`agent-node/agent_node/daemon.py:88,400-487,2253-2285` | 轮询确实不是最优（丢工具卡/思考且不落 `session_events`）；但「没改事件路由」**不属实**——Studiolo 早已接通 `on_session_event` → `daemon._on_external_session_event` 实时转发回合外事件，2s 轮询是因为 `lazy=True` 漏推及未入 `session_events` 日志而打的补丁 |

---

## 二、T3 Code 的具体机制

1. **会话与连接的生命周期**：
   - `apps/server`（`ProviderSessionManager`）常驻托管所有上游进程，客户端永不直连上游。拓扑由 `capabilities.sessions.supportsMultipleProviderThreadsPerSession` 控制（`apps/server/src/orchestration-v2/Orchestrator.ts:1810-1828`）：
     - **共享进程型**（1 实例 1 进程/连接服务多 thread）：Codex（`CodexAdapterV2.ts:357,1746,1849`，per-thread 空闲 `unloadThread` 释放写锁）与 OpenCode v2（`packages/provider-opencode/src/server/v2/adapter.ts:137,4035-4038`）。
     - **每会话独立进程型**（1 thread = 1 进程/连接）：Claude（`ClaudeAdapterV2.ts:658,15506`）、ACP/Antigravity/Grok/Kiro/ACP Registry（`packages/provider-acp/src/server/adapter.ts:956`、`AcpSessionRuntime.ts:1877-1884`）、OpenCode v1（`packages/provider-opencode/src/server/adapter.ts:120-121,3248-3250`）、Cursor/Pi/Muse。
   - **回合结束后连接保留**：默认空闲保留 `DEFAULT_IDLE_TIMEOUT_MS = 2m`（无原生 resume 能力时 `NO_NATIVE_RESUME_IDLE_TIMEOUT_MS = 30m`），释放前探测 `hasPendingBackgroundWork`（共享型探测 `hasPendingBackgroundWorkForThread`），有后台任务则续期钉住，最长 `DEFAULT_MAX_IDLE_PIN_MS = 4h`，任何 `providerActivity: true` 重置钉住计时（`apps/server/src/orchestration-v2/ProviderSessionManager.ts:81-85,1676-1821,2166-2267`）。

2. **回合外消息怎么进 UI**：
   - **两条路径，均零轮询**：
     - **路径 A（新开一等 Continuation Run）**：通过 `ProviderContinuationRequests` 队列（`packages/provider-core/src/server/ProviderContinuationRequests.ts:15-58`）交由 `ProviderContinuationService` 派发标准 `message.dispatch`（`createdBy: "agent"`、`dispatchMode: "queue_after_active"`，带 `runId`、`messageId` 与 `source: { kind: "background_task" }` 通知标记，`apps/server/src/orchestration-v2/ProviderContinuationService.ts:62-350`）。支持两种投递模式：
       1. `delivery: "adapter_buffered"`（`creationSource: "provider"`）：用于会自发推回合外消息的 ACP / Claude / OpenCode / Muse / Pi / Cursor；适配器先把帧攒进 `wakeBuffer`，触发一次带 generation 门闩的 continuation 请求，新 run 启动 `startTurn` 时**不向远端发 prompt**，直接回放 `wakeBuffer`（`packages/provider-acp/src/server/adapter.ts:6365-6438,6562-6683,10823-10857,11026-11097`；`ClaudeAdapterV2.ts:14937-15035`；`provider-opencode/src/server/v2/adapter.ts:2371-2378,3121-3127`）。
       2. `delivery: "message_text"`（`creationSource: "server"`）：用于**不会自唤醒**的 Codex 后台命令/直接子代理完成（`CodexAdapterV2.ts:6109-6156,7529-7564`），服务端拼唤醒文本发起真实新回合。
     - **路径 B（晚到更新归回原 Run）**：`RunExecutionService` 在前台 `turn.terminal` 后若仍有 `activeBackgroundTurnItems` 或 `hasPendingBackgroundWorkForThread`，保持事件订阅不关（`RunExecutionService.ts:1698-1727`），经 `CodexAdapterV2` 的 `settledTurns`（`:2490,5323-5327`）及 `inheritedBackgroundTurnItems`（`RunExecutionService.ts:73,131-157`）把晚到输出/完成态精准更新到原 `runId` 的原条目上。

3. **结束判定**：
   - 编排层分离「前台 run 终态（`turn.terminal` 立即解锁输入框与打 checkpoint，`RunExecutionService.ts:598-601,2026-2030`）」与「订阅结束（`shouldStopProviderEventIngestion`，等待后台条目与子代理全清零，`:1698-1727`）」。
   - 各 provider 终态：Codex 为显式 `turn/completed`（`CodexAdapterV2.ts:7898-7943`）；Claude 为 `message.type === "result"` + `CLAUDE_WAKE_TURN_START_DEADLINE = 2m` 兜底（`ClaudeAdapterV2.ts:396,5221,15030-15035`）；OpenCode 为 `session.status === "idle"` / `session.idle` / `session.error`（`provider-opencode/src/server/adapter.ts:2952-2967,3114-3158`）；ACP 为混合判定——v2 用 `state_update: "idle"`（`provider-acp/src/server/adapter.ts:7027-7033`），Antigravity 用 `replyEndsWithUsageUpdate: true` 等 `usage_update`（`AntigravityAdapterV2.ts:261`、`provider-acp/src/server/adapter.ts:6971-6977`），通用 deferred finalize 用 `ACP_DEFERRED_FINALIZE_DEBOUNCE = 3000ms` / `ACP_OPEN_REPLY_QUIET_LIMIT = 2m`（`:170-172,10059-10089`），并用 `postSettleCommandHold = 30m` 防孤儿后台命令卡死（`AntigravityAdapterV2.ts:265-268`）。

4. **去重与重连**：
   - SQLite `orchestration_events` 全局单调 `sequence` + `prunedThroughSequence` 元数据（`apps/server/src/persistence/OrchestrationEventStore.ts:38,152,168,697-704`）+ `commandId` 写幂等回执（`EventStore.ts:52,129-132`）；客户端用 `ConnectedLease.generation`（`packages/client-runtime/src/connection/supervisor.ts:112,194-230`）与 `afterSequence > highWater` 检测回滚/重置。
   - 重连调用 WS RPC `orchestrationV2.subscribeThread({ threadId, afterSequence, ... })` / `subscribeShell`（`apps/server/src/ws.ts:930-1165`；`packages/client-runtime/src/state/threads.ts:1101-1211`）及 HTTP `?resumeFrom=<seq>`（`orchestration-v2/http.ts:86-160`）。
   - **先订后查零漏帧**：`replayAndBufferProjectedLiveEvents` 先订内存 `PubSub` 再查 SQLite（`LiveStreamBudget.ts:325-350`），客户端按 `if (item.sequence <= sequence) continue` 幂等去重（`threads.ts:561-563`、`threadStream.ts:55`）。
   - 截断/超预算自动降级快照：thread 重放上限 `128 条 / 1 MiB`（`ThreadStream.ts:18-23,100-118`），shell 上限 `1000 条 / 8 MiB`（`ShellStream.ts:45-80`），读前后双检 `prunedThrough`（`ws.ts:1080-1085,1125-1141`），超限或截断无缝发 `snapshotThenLive`。慢客户端超 `LIVE_STREAM_MAX_ITEMS = 1000 / 8 MiB`（`LiveStreamBudget.ts:18-19,67-84`）仅断开该连接让其按游标重连。

5. **多客户端**：
   - **100% 服务端广播**，绝不重复连上游。`OrchestrationEventStore` 事务提交后发布到单一 `PubSub`（`OrchestrationEventStore.ts:306,755`），每个桌面窗/Web/Mobile 独立建 `subscribeThread` 流，各自隔离 `50ms` 合并器（`ThreadLiveEventCoalescer.ts:18,79-160`）、`LiveStreamBudget` 与 `withOutputWindow` 滑动窗口（`terminal/OutputProtocol.ts:30-34`）；移动端后台推送由 `AgentAwarenessRelay`（`apps/server/src/relay/AgentAwarenessRelay.ts:58-100`）订阅服务端事件发 APNs/FCM。

6. **有没有任何轮询**：
   - **无任何 chat/transcript 轮询**；唯一与上游输出相关的 2s 轮询是 OpenCode v2 针对**运行中后台 shell** 的游标拉取 `fetchShellOutput`（`packages/provider-opencode/src/server/v2/adapter.ts:4040-4079`），以及 Claude 对本地 task 输出文件 `250ms` tail（`ClaudeTaskOutputTail.ts:10,69-86`）和 forked-skill JSONL `1s` 轮询（`ClaudeAdapterV2.ts:411-412,9832`）。完整定时器见第四节。

7. **PTY 兜底**：
   - 有独立交互终端子系统 `TerminalManager`（`apps/server/src/terminal/Manager.ts:201-268`，`node-pty` 多端共享），但**与结构化 agent UI 事件完全隔离，不作兜底**；agent 产生的命令输出统一投影到结构化 `command_execution` 条目。

8. **最有价值的三条可抄设计**：
   - **双模 `ProviderContinuationRequest`（`adapter_buffered` vs `message_text`）**：`packages/provider-core/src/server/ProviderContinuationRequests.ts:15-35` + `ProviderContinuationService.ts:139-294` + `provider-acp/src/server/adapter.ts:6365-6447,10823-10857` —— 用同一编排原语统一自唤醒（Hermes/ACP/OpenCode）与非自唤醒（Codex）两类上游。
   - **两阶段完成 + 后台钉住生命周期**：`RunExecutionService.ts:1686-1727,2026-2055` + `ProviderSessionManager.ts:81-85,1676-1826` —— 前台 `turn.terminal` 秒解输入框，事件订阅和进程释放按 `hasPendingBackgroundWork` 延迟钉住（4h 上限，活动即续期）。
   - **先订后查 + 有界重放/自动快照 + 每订阅者合并与内存预算**：`LiveStreamBudget.ts:18-19,67-84,325-350` + `ThreadStream.ts:18-23,100-118` + `ThreadLiveEventCoalescer.ts:18,79-160` —— 无锁无缝重连，慢手机端绝不拖垮桌面端。

---

## 三、Orca 的具体机制

1. **会话与连接的生命周期**：
   - 三层进程架构：**Terminal Daemon**（`daemon-entry.ts`，最长寿，托管 PTY 与 `ProviderRelay`，跨 Electron 与 `orcad` 重启存活，`src/main/orcad/daemon/orcad-daemon-supervision.ts:65-68`）→ **Host**（`orcad` / Electron Main，跑 `StructuredAgentSessionHost`、`AgentSessionJournal` 与 RPC 服务，`structured-agent-session-host.ts:29-138`）→ **ACP 子进程**（每 `chatKey` 1 进程 1 stdio JSON-RPC 连接，`src/main/acp/session/acp-structured-session-adapter.ts:74-100`，支持 relay 时由 Terminal Daemon 托管 `launchRelayedAcpAgent`，`acp-kept-agent.ts:221-261`）。
   - **回合结束后连接保留，甚至跨应用退出保留**：Host 运行期由 `StructuredAgentSessionIdleSweep` 每 `5m` 检查默认 `30m` 空闲回收（有 `activeTurn || childWorkOpen || hasOpenDispatch || actionablePrompt` 绝不回收，`structured-agent-session-idle-sweep.ts:15-16,59-70,181-214`）；App 退出时 `quitKeepsStructuredAgent` 把 relayed 进程移交 Terminal Daemon（`structured-agent-session-quit-keeps-agent.ts:9-22`），脱管期由 `ProviderRelayIdleStop`（`provider-relay-idle-stop.ts:212-310`）与 `24h` 上限 `ProviderRelayDetachedCap`（`provider-relay-detached-cap.ts:16-19`）管理，重连时 `AcpKeptSession` 从缓存秒答 `initialize`/`session/load` 并释放挂起输出（`acp-kept-session.ts:22-99,141-165`）。

2. **回合外消息怎么进 UI**：
   - 全程事件推送：`AcpAgentConnection` 常驻订阅 `session/update` 与方言扩展通知（`acp-structured-acquire.ts:123-131,158-190`）→ `AcpTimelineTranslator.notification`（`acp-timeline-translator.ts:176-281`）→ `AcpStructuredLane`（`acp-structured-lane.ts:141-156`）→ SQLite `AgentSessionJournal` → `AgentSessionSubscribers.deliverFrames` 推送给 UI（`structured-agent-session-subscribers.ts:176-198`）。
   - **归属与 `AcpAgentTurns`（`agent:<uuid>`）**：优先级为 `providerTurn ?? open ?? this.agentTurns.mint(opens, at, update)`（`acp-timeline-translator.ts:204-213`）：
     1. 声明 `reactiveWakeups: true` 的方言（如 `antigravity-dialect.ts:249`、`codebuddy-dialect.ts:83`、`qwen-code-dialect.ts:74`）在无活跃回合收到实质性更新（`ACP_SUBSTANTIVE_UPDATES`，`acp-session-update.ts:13-20`）时，由 `AcpAgentTurns.mint()` 铸造 `agent:<uuid>`（`acp-agent-turns.ts:24-36`，设 `STOP_GRACE_MS = 5000ms` 抑制 Stop 后尾帧，忽略已结束工具的尾帧）；
     2. 正常 `end_turn` 时仍在运行的工具由 `AcpAgentTurns.background()`（`acp-agent-turns.ts:61-74`）降级为后台任务，后续 `tool_call_update` 原地更新任务行不开新回合（`acp-session-update.ts:83-87`）；
     3. `AcpTurnMessages.owner()` + `rejection()`（`acp-turn-messages.ts:37-90`）将具名消息钉在原回合，已结算回合的晚到分片以 `reason: 'turn-settled'` 丢弃，防止串台污染下一回合。

3. **结束判定**：
   - 用户发起回合（`prompt:*`）：以 `session/prompt` JSON-RPC 响应 `stopReason` 为准（`acp-structured-turns.ts:245-262`、`acp-prompt-turns.ts:88-102`）。
   - 回合外自发回合（`agent:*`）：由 `AcpAgentTurnQuiet` **两档静默 debounce** 收尾（`src/main/acp/journal/acp-agent-turn-quiet.ts:4-52`）：无运行中工具 **`QUIET_MS = 20_000ms`**，有运行中工具 **`CALL_QUIET_MS = 120_000ms`**（超时后仍运行工具转为后台任务）；**每帧重置，等待用户审批/提问（`asking === true`）时暂停计时**（`:31,49-52`）；用户点 Stop、发下一条消息或 `/compact` 时立即同步结束（`acp-structured-stop.ts:34`、`acp-structured-turns.ts:169,233`）。

4. **去重与重连**：
   - **Daemon ↔ Host（`ProviderRelaySpool` + `AcpRelayAckFloor`）**：每行 stdout 赋予单调 `seq`（`1 MiB` 内存 + `16 MiB` 磁盘 spool，`provider-relay-spool.ts:8-9,36,98-103`）；重连调用 `relayAttach({ relayId, fromSeq, kept: true })`（`provider-relay.ts:151-200`）；`AcpRelayAckFloor` 把 ack 下界钉在所有未关闭工具/消息的起始 `seq`（`acp-relay-ack-floor.ts:48-182`），实现重启整条幂等重放；若触发 16 MiB 强截断，带回 `truncatedThrough/cutKeys`，`AcpRelayItemContinuation` 自动改键 `${tag}:${messageId}` 开续行不覆盖已存正文（`acp-relay-item-continuation.ts:39-189`）。
   - **Host ↔ UI（`AgentSessionJournal`）**：游标 `{ epoch, sequence }`，上下文改写/压缩通过 `context-v1:<sha256>` 换代 epoch（`journal-context-epoch.ts:6-19`）；重连调 `agentSession.subscribe({ sessionId, cursor })`（`structured-agent-session-subscribe-method.ts:20-96`），`resolveJournalResume` 校验返回 `epoch_changed | cursor_ahead | cursor_compacted` 时下发 `reset` 全量快照，增量超一页直接降级 `snapshot`，否则发 `batch`（`journal-cursor.ts:37-86`、`agent-session-subscriber-catch-up.ts:141-200`）。

5. **多客户端**：
   - **服务端单上游 + 多订阅者扇出**：Terminal Daemon 强制单 Host 接管（`ProviderRelay.attachedClientId`，`provider-relay.ts:21,127-129`）；Host 用 `AgentSessionSubscribers`（`structured-agent-session-subscribers.ts:44,81-122,176-198`）为桌面/移动端分别维护独立游标与 `SubscriberDeliveryLane`（单飞投递、合并待发 `catch-up`/`live-text`，单订阅者超字节上限仅逐出自己不拖累他人，`agent-session-subscriber-delivery-lane.ts:56-156`）。

6. **有没有任何轮询**：
   - **结构化会话（`agentSession.subscribe`）零 transcript 轮询**；但针对 **PTY 伴生聊天浮层（旧路径 `nativeChat.subscribe`）**，通过 `fs.watch` + `1_000ms` 补偿定时器读本地 `.jsonl`（`transcript-watch-scheduler.ts:1-3,53-63`），OpenCode SQLite 浮层则用 `1_000ms` 轮询（`transcript-opencode-subscribe.ts:17,85-90`）。完整定时器见第四节。

7. **PTY 兜底**：
   - PTY 模式下用 **4 层证据优先级引擎**（`evaluateTuiIdle`，`src/main/runtime/terminal/wait/tui-idle-evidence.ts:200-270`）感知后台完成与阻塞：① **Managed Agent Hooks**（本机 HTTP 回调，含 Claude `claudeTaskWakeupPending` 后台唤醒否决与 Codex `750ms` 终帧等待，`tui-idle-hook-lane.ts:68-158`）；② **OSC 7501 程序状态 + OSC 标题**（hooks 静默 2m 时接管，`agent-hooks/README.md:11-27`、`terminal-derived-agent-facts.ts:20-32,92-160`）；③ **`agent-state-rules` 声明式 JSON 规则**（匹配 headless xterm `screen`/输出尾部 `text`/`title`，支持输入态一票否决，`agent-state-rules-engine.ts:17-160`）；④ **`3s` 静默判定 + 按需 `2s` `terminal.wait` 轮询**（`terminal-idle-policy.ts:2-6`、`terminal-idle-polls.ts:28-76,357-360`）。
   - **与结构化 ACP 不共用 UI 事件流**：ACP 走 `agentSession.subscribe`（`AgentSessionJournal` 帧），PTY 走 `terminal.subscribe`（二进制终端帧 + headless xterm 快照）+ 侧栏状态表 + 可选 `nativeChat.subscribe` 文件浮层，完全解耦。

8. **最有价值的三条可抄设计**：
   - **`AcpAgentTurns` + `AcpAgentTurnQuiet`（含 Stop 保护窗与审批暂停）**：`acp-agent-turns.ts:8-75` + `acp-agent-turn-quiet.ts:4-81` + `acp-turn-messages.ts:37-90` —— 解决无显式终态续写回合的铸造、防抖（20s/120s）、审批免超时、防 Stop 尾帧误触发及 `turn-settled` 防串台。
   - **Context Epoch 游标 + 合并式 `SubscriberDeliveryLane`**：`journal-cursor.ts:9-90` + `journal-context-epoch.ts:6-19` + `agent-session-subscriber-delivery-lane.ts:61-156` —— 压缩/回退即换 epoch 强制重建，慢移动端自动合并或单独断流重拉。
   - **带 `AckFloor` 与 `Cut-Continuation` 改键的守护进程 Spool**：`provider-relay-spool.ts:8-145` + `acp-relay-ack-floor.ts:48-182` + `acp-relay-item-continuation.ts:39-189` —— 即使重启或 16 MiB 溢出截断，也保证流式消息绝不覆盖丢失。

---

## 四、两家是否轮询 / 它们的定时器清单

**明确结论**：**T3 Code 和 Orca 在结构化会话路径上均不使用 Studiolo 这种「每 2 秒拉一次 transcript」的做法**；两者都靠 **服务端常驻上游流 + 持久化事件日志（SQLite seq/epoch）+ WS/IPC 推送 + 重连游标增量/快照补齐** 替代。仅 Orca 的**旧版 PTY 聊天浮层（`nativeChat.subscribe`）**存在 `fs.watch` + `1s` 文件/SQLite 补偿轮询，T3 Code 仅对 **OpenCode v2 运行中后台 shell 输出**保留 `2s` 游标拉取（聊天正文走 SSE）。

### T3 Code 定时器清单

| 位置（文件:行号） | 机制与周期 | 对象与用途 |
|---|---|---|
| `apps/server/src/socketHeartbeat.ts:7,13-26` | 周期 `20s` | WS 服务端发 Pong 防反代 60s 断连 |
| `apps/server/src/orchestration-v2/ThreadLiveEventCoalescer.ts:18,122` | 合并窗 `50ms` | 合并高频流式 delta 帧降低前端重绘 |
| `apps/server/src/orchestration-v2/CommandOutputHub.ts:32-34,245` | 节流 `100ms`（溢出 `500ms`） | 节流推送命令 stdout |
| `apps/server/src/orchestration-v2/ProviderSessionManager.ts:81-84,1733,1803,2173` | 空闲 `2m`/`30m`，钉住上限 `4h` | 空闲回收上游进程/卸载共享 thread（有后台工作则延后） |
| `apps/server/src/orchestration-v2/EffectWorker.ts:809,1094,1137`；`EffectOutbox.ts:811` | `100ms` 锁重试 / `30s` 活性扫 / `1h` 清理 | Outbox 补偿唤醒与旧行清理 |
| `apps/server/src/orchestration-v2/Adapters/ClaudeTaskOutputTail.ts:10,69-86` | `250ms` tail | 补读 Claude SDK 未流式吐出的本地 Bash 任务输出文件 |
| `apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts:396,411-412,9832,15031` | `1s` 子进程/skill transcript；`2m` wake 超时 | 追踪子 PID、读取 forked skill JSONL、限制无响应唤醒 |
| `packages/provider-opencode/src/server/v2/adapter.ts:648-654,4040-4079` | **`2s` (`Schedule.spaced`)**；`2s..30s` 重连 | **仅拉取运行中后台 shell 的游标输出**（非 transcript）；SSE 退避重连 |
| `packages/provider-acp/src/server/adapter.ts:170-172,10066,10091-10121`；`AntigravityAdapterV2.ts:265-267` | `3s` debounce / `2m` open-reply / `30m` hold | ACP 回合后 continuation 延迟终态与孤儿命令超时 |
| `apps/server/src/terminal/Manager.ts:112-114,2421,3396-3401`；`preview/PortScanner.ts:93,1060` | `250ms` 落盘；`1s..60s` `ps`；`3s` 端口扫 | 用户 PTY 历史落盘、前台命令徽标、预览端口发现 |
| `packages/client-runtime/src/connection/supervisor.ts:65-84`；`state/server.ts:1653-1766` | `100ms`/`1s` 探活；`5s` 宿主机指标；`60s` PR | 连接探活与非聊天元数据面板（`threads.ts`/`shell.ts` 零轮询） |

### Orca 定时器清单（全仓受 `config/recurring-timer-baseline.txt:1-99` CI 棘轮管控）

| 位置（文件:行号） | 机制与周期 | 对象与用途 |
|---|---|---|
| `src/main/acp/journal/acp-agent-turn-quiet.ts:5,7,35` | `setTimeout` `20s` / `120s` | ACP 无提示 `agent:*` 回合静默收尾（审批时暂停） |
| `src/main/acp/journal/acp-structured-lane.ts:29,273` | `setTimeout` `250ms` | Journal 背压后重试排空 backlog |
| `src/main/provider-relay/relayed-provider-output.ts:14` | `setTimeout` `1s` | 批量发送 `relayAck` 给 Terminal Daemon |
| `src/main/daemon/provider-relay/provider-relay-idle-stop.ts:268`；`provider-relay-detached-cap.ts:17,19` | 用户空闲阈值（默认 `30m`）；`24h` 上限 / `60s` 未认领 | 脱管 relayed 进程回收与硬上限保护 |
| `src/main/native-chat/agent-session-wire/host/structured-agent-session-lease-renewer.ts:9,40` | `setInterval` `10s`（TTL `30s`） | 续期 SQLite 会话所有权租约 |
| `src/main/native-chat/agent-session-wire/termination/structured-agent-session-idle-sweep.ts:15,73` | `setInterval` `5m` | 清理空闲超 30m 且无后台工作的子进程 |
| `src/main/native-chat/agent-session-wire/recovery/structured-agent-session-usage-limit-continue.ts:25,62` | `setInterval` `10s` | 限流恢复后自动续跑 |
| `src/main/native-chat/transcript-watching/transcript-watch-scheduler.ts:1-3,49,57`；`transcript-opencode-subscribe.ts:17,89` | `fs.watch` `40ms` + `1s` 补偿；OpenCode `1s` | **仅旧版 PTY 聊天浮层（`nativeChat.subscribe`）**读盘/SQLite |
| `src/main/runtime/terminal/wait/terminal-idle-polls.ts:28,76,357-360` | **按需 `setInterval` `2s`**（无 waiter 即停） | 仅 `terminal.wait` 等待期间扫描前台进程与阻塞屏 |
| `src/main/runtime/terminal/output/terminal-derived-agent-facts.ts:21,32`；`agent-state-rules-live-update.ts:25` | `10m` 续约；`4h` 规则热更 | OSC 7501 状态租约续期；拉取最新终端状态规则 |
| `src/main/runtime/rpc/transports/websocket/remote-runtime-server-heartbeat.ts:5,8`；`relay-control-liveness.ts:13-37` | `15s` / `8s` / `10s` 心跳 | WebSocket 与移动云中继连接保活 |

---

## 五、riri 结论里错的地方（重点）

1. **Codex `process/exited` 属于看名猜义，完全错配协议语义**：riri 只看了 `tests/fixtures/codex/protocol.json:1` 的方法名列表，误以为 `process/exited` / `process/outputDelta` 是 Codex agent 后台命令退出通知，甚至设计了 `threadId = params.threadId; process/exited → continuation`（`docs/design-session-event-bus.md:48,52,164-165`）。实际 schema（`t3code/packages/effect-codex-app-server/src/_generated/schema.gen.ts:3019-3053`）证明它们是客户端 `process/spawn` 的独立通知，**根本没有 `threadId`/`turnId`**。
2. **误判 Codex 会自发产出回合外续写**：riri 认为 Codex 后台命令退出后会自己继续吐 `item/completed` + `turn/completed` 构成新续写回复（`design-session-event-bus.md:52,167`）。T3 Code 源码（`CodexAdapterV2.ts:6131-6156,7529-7564`）证实 **Codex 不会自动唤醒已结束的父回合**；晚到的 `item/commandExecution/outputDelta` 和 `item/completed` 只更新**旧 `turnId`** 的工具条，且可能因 `openai/codex#53488` 漏发（需 `thread/backgroundTerminals/list` 对账）。若要 agent 续写，必须由节点主动发新 `turn/start`。
3. **Hermes 漏看了 `session_authority`（canonical）双模式分叉，导致 3 处方案直接报错**：
   - riri 只读了 legacy `tui_gateway/server.py` 与 `methods_session.py`，把 `session.activate` 写入接入方案（`design-session-event-bus.md:34,147`），但在 canonical 模式（`hermes gateway`）下 **`session.activate` 不存在且被禁止回退（`-32601`）**（`gateway/session_controls.py:224-288`、`tui_gateway/ws_legacy_fallback.py:32-36,60-61`）；
   - riri 把 `session.events.since(sid, lastSeq)` 写成不传 `replay_epoch`（`design-session-event-bus.md:36,154`），在 canonical 模式下会**恒触发 `truncated=True, events=[]`**（`gateway/session_events.py:130-133`），且误以为 `epoch` 只在进程重启时变化（实际每会话缓存淘汰/release 都会变）；
   - riri 按 `admission_id` 统一做 run 归属（`design-session-event-bus.md:126,151`），但 **legacy `hermes serve` 根本不在事件帧上打 `admission_id`**（`tui_gateway/prompt_turn.py:429,785,1205`），直接按 `admission_id` 匹配会把 legacy 正常回合全误判为 continuation。
4. **忽略了 Studiolo 现有的 Hermes 回合外推送代码与真正病因**：riri 称当前「消费者随回合消失、因为没改事件路由才用 2s 轮询」（`design-session-event-bus.md:81-84`），实际本仓已有 `hermes_ws.py:518-521` → `daemon.py:400-487`（`on_session_event` + `map_external_gateway_event`）在回合外实时转发 Hermes 事件；真正导致漏推和落盘断裂的是 `hermes_ws.py:588-589` 传了 `lazy=True`（冷恢复不启通知线程）以及 `_on_external_session_event` 绕过了 `session_events` SQLite 日志。
5. **OpenCode v1/v2 事实混淆**：riri 把 `/event`（v1）和 `/api/event`（v2）混为一谈都说成全局流且带 `durable.seq`（`design-session-event-bus.md:58-59,178-185`）。实际 `openapi.json` 证明 v1 `/event` 按 `?directory` 过滤（全局是 `/global/event`）且**完全无 `durable.seq`**（断线无法 `history?after=seq`）；同时漏掉了 v2 原生的单会话持久重放流 `/api/session/{sessionID}/event?after=`。
6. **Antigravity 收尾机制与因果归因有误**：把需要 debounce 归因于「ACP 无 `seq`」（实为无 `session/prompt` 响应终态）；且写死 `1.5s` 短 debounce 并称「T3 同款」（`design-session-event-bus.md:138,196`）——实际 T3 Code 对 `agy` 启用 **`replyEndsWithUsageUpdate: true`** 等 `usage_update` 收尾，兜底 debounce 为 **`3s`** + open-reply **`2m`** + command hold **`30m`**（`AntigravityAdapterV2.ts:261-268`、`provider-acp/src/server/adapter.ts:170-172`），Orca 则用 **`20s / 120s`** 两档且审批时暂停（`acp-agent-turn-quiet.ts:5,7,31`）；1.5s 在模型思考停顿或等审批时会把单轮回复切碎。

---

## 六、如果要实现"回合外推送"，你建议的最优架构

```
上游常驻通道 ──► Adapter(只产标准内部事件) ──► SessionBus(按 provider+sid，复用现有 session_events.py SQLite)
                                                ├─ 1. 事务落盘 (epoch, seq++) → 先订后查 PubSub 广播多端
                                                ├─ 2. RunRouter（单一归属入口，禁止旁路直发 WS）
                                                └─ 3. ContinuationCoordinator（双模：adapter_buffered / message_text）
```

**状态机（每会话）**：
- `IDLE`：无活跃前台 run；保留 `settledRuns`（有未完成后台工具的旧 run 映射）与 `stoppedAt`（5s Stop 保护窗）。
- `ACTIVE_PROMPT(runId)`：用户发 prompt 进入；收到显式终态转 `IDLE`（若仍有运行中工具，将其 `callId` 记入 `settledRuns` 保持监听）。
- `CONTINUATION(runId, source)`：在 `IDLE` 收到新实质内容（且不在 Stop 保护窗）进入；收到新用户 prompt、Stop 或各自终态条件时结算回 `IDLE`。

**各家归属与收尾规则**：
- **Hermes**：始终用 `session.resume`（canonical 不调 `activate`；legacy 需收后台通知的会话禁 `lazy=True`）。canonical 按 `(admission_id, execution_generation)` 归属、重连带 `replay_epoch` 调 `session.events.since`（`truncated` 即落 snapshot）；legacy 按「单活回合槽 + `message.start`/`message.complete`」归属。
- **Codex**：常驻 `app-server`；`item/commandExecution/outputDelta` 与晚到 `item/completed` 按 `turnId` 优先路由到 `activeRun` 或 `settledRuns`（原地更新旧卡，不新开气泡），并调用 `thread/backgroundTerminals/list` 校验无孤儿卡；若产品需要后台完成后让 Codex 自动总结，走 `message_text` 主动发一轮 `turn/start`（而非等不存在的 `process/exited` 续写）。
- **OpenCode**：v2 优先单会话持久流 `/api/session/{id}/event?after=seq`（或常驻 `/api/event` 按 `sessionID` 分发 + `durable.seq`）；v1 用 `/global/event` 常驻分发（无 `seq`，断线走 `session.snapshot` 历史对账），终态为 `session.idle` / `session.execution.*`。
- **Antigravity (`agy acp`)**：常驻进程，回合外 `session/update` 仅在实质更新时开 `CONTINUATION`；收尾优先用 `usage_update`（T3 同款 `replyEndsWithUsageUpdate`），兜底用两档静默（文本 `15–20s` / 有运行中工具 `120s`），**等待审批/表单时暂停计时器**，30m 硬超时释放孤儿工具。

**与 riri 方案的关键不同之处**：
1. **复用并统一现有 `session_events.py` SQLite 日志 + 先订后查**：riri 另起纯内存 `SessionStream` 未写持久化日志；所有回合外/续写帧必须写进 `session_events` 才能与多端 `session.snapshot` / `events.since` 闭环，取代现 `daemon.py:448-487` 的旁路直发。
2. **拆分「晚到工具更新归旧 run」与「双模 continuation」**：修正 riri 对 Codex 的误判，Codex 后台完成先更新 `settledRuns`，按需由 `message_text` 显式唤醒，不用 `process/exited`。
3. **Hermes 全面兼容 canonical/legacy 双协议**：废除对 `session.activate` 与无 `replay_epoch` 重放的依赖，取消 legacy 下的 `lazy=True` 和强制 `admission_id` 归属。
4. **OpenCode 分治 v1/v2，agy 废除 1.5s 短防抖**：OpenCode v1 改 `/global/event` 且不假定 `durable.seq`；agy 改 `usage_update` + 20s/120s 审批感知静默窗 + 5s Stop 保护窗。
5. **慢端背压隔离**：沿用 Orca/T3 的每订阅者有界队列与 `50ms` 合并器，慢移动端溢出仅断自己重拉，不阻塞节点总线。
