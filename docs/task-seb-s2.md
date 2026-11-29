# 任务 S2 · 先落盘再推送（断线不丢）+ 外部回合补 turn.started + 旧 epoch 分页

## 前置（已完成，别重做）

S1 = `fd92ef0`：事件日志默认启用；`session.snapshot` 能按 `recorded_epoch` 读到重启前的历史。
**不得回退**：默认启用、显式 epoch 优先、`events.since` 兼容旧 epoch。

## 本阶段三个目标

### 1. Core WS 离线时，回合外事件也要落盘

现状（已核实）：
- `daemon.py:476-487` `_on_external_session_event` 里 `ws = self._ws; if ws is None: return` —— **在落盘之前就返回**。
- 真正的落盘在 `_send_ws`（`daemon.py:691-700`：先 `record` 再 forward）。

要求：
- 改成「**先写 SQLite，再尽力推送**」：即使 `ws is None`，也要把映射后的 frame 写进 `_session_event_log`（线程池调用，别阻塞事件回调）。
- 推送失败（`OSError` / `ConnectionClosed`）已被 `_dispatch_external_frame` 吞掉，保持。
- 不要在回调里 await；保持 `_on_external_session_event` 的同步签名（可用 `loop.create_task` / `asyncio.to_thread` 包一层）。

### 2. 外部回合要落 `turn.started`

现状：`message.start` 和 `session.info{running:true}` 只 mint `run_id` 然后 `return`（`daemon.py:456-465`），从不落 `turn.started`。结果：外部回合在快照里没有 `turn.started`，`fold` 出来的消息缺少回合边界。

要求：
- 在 mint `run_id` 的那一刻，落一帧等价于 `Accepted` 的 frame（`{type:"Accepted", provider:"hermes", sessionId, runId, requestId:runId, startedAt}`），让 `SessionEventLog.record` 写出 `turn.started` + `session.running=true`。
- **不要**带 `prompt`（`record` 只有在 `prompt is not None` 时才写 `message.user`，外部回合不能伪造用户消息）。
- 只落盘一次：同一 run 重复的 `message.start` / `running:true` 不重复写。

### 3. 旧 epoch 的 `session.older` 分页

S1 遗留：`session.older` 仍固定用 `log.epoch`（`daemon.py:958`），但重启后的客户端持有旧 epoch 的 `beforeCursor` → `invalid_cursor`。

要求：
- `is_older` 时先按 `log.epoch` 计算；若 `window_snapshot` 返回 `None`（游标不存在），**再用 `session_owner(session_id, log.epoch)` 解析出的 `recorded_epoch` 重试一次**。
- 两次都失败才返回 `invalid_cursor`。
- 返回体里的 `epoch` 用实际命中的那个 epoch。

## 必读

- `agent-node/agent_node/daemon.py`：`_on_external_session_event`（`:448-500`）、`_dispatch_external_frame`（`:441-447`）、`_send_ws`（`:691-740`）、`_read_session_replay`（`:883-1000`）
- `agent-node/agent_node/session_events.py`：`record`（`:642-730`）、`EventStore.session_owner`（`:205`）
- `agent-node/tests/test_session_replay.py`、`test_session_events.py`（S1 新增的用例）

## 测试（必须新增）

1. **离线落盘**：把 daemon 的 `_ws` 置为 None，触发一条外部 `TextDelta`（走 `_on_external_session_event`）→ 等待后台任务完成 → 断言 `store.events_since`/`snapshot` 里能看到该事件。
2. **外部回合 turn.started**：同样的离线场景发 `message.start` → 断言快照里出现 `turn.started`，且**没有** `message.user`。
3. **重复 message.start 不重复**：同一 run 连发两次 `message.start` → 只有一条 `turn.started`。
4. **旧 epoch 分页**：写入 epoch A 的多页数据 → 新 epoch B 的 log → 用 A 的 `beforeCursor` 调 `session.older` → 成功返回上一页，`epoch == A`。

## 禁止

1. 不改前端、不改适配器、不删轮询（S4 才删）
2. 不改数据库 schema
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
```
基线：`1 failed, 541 passed`。失败集合必须不变。

## 交付格式

同以往：改动文件（`文件:行`）、门禁真实输出、与任务书不一致处、中断续跑点。
