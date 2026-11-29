# 任务 S1 · 会话事件日志跨重启不丢 + 默认启用

## 背景（已核实，别重新推导）

- 节点把实时帧归一化后写进 SQLite（`agent_node/session_events.py`），供 `session.snapshot` / `session.events.since` / 多端补洞使用。
- 但 `SessionEventLog.epoch` 是**每次进程启动新生成的 uuid**（`session_events.py:46` `_NODE_EPOCH`，`:640`）。
- `daemon.py` 的快照分支在 `provider` 已给出时**跳过** `session_owner()` 查询（`daemon.py:915-925` 的 `if provider is None:`），随后用 `log.epoch` 读快照（`:953`）并回 `"epoch": log.epoch`。
- 结果：节点一重启，客户端带 `provider` 请求 `session.snapshot` → 用新 epoch 查旧数据 → **空快照**，历史"消失"。
- 另外 `SessionEventLog` 需要 `STUDIOLO_SESSION_EVENTS=1` 才创建（`daemon.py:368-370`）。

## 本阶段目标（只改 agent-node，不碰前端）

1. **默认启用**持久事件日志：`STUDIOLO_SESSION_EVENTS` 未设置时创建 `SessionEventLog`；显式 `0/false/off` 时禁用（保留开关，便于排障）。
2. **快照按已记录的 epoch 读**：
   - 新增/复用「解析该会话实际记录的 epoch」逻辑：优先用请求里显式给的 `epoch`；没有就用 `store.session_owner(session_id, log.epoch)` 返回的 `recorded_epoch`；都没有才用 `log.epoch`。
   - **即使 `provider` 不为 None** 也要解析（当前 bug 就出在这里）。
   - 用解析出的 epoch 调 `store.snapshot(...)`，并把 `epoch` 回给客户端。
3. `session.events.since` 的现有行为保持不变（客户端显式 epoch 优先；`epoch not in (log.epoch, recorded_epoch)` 才返回 `snapshotRequired`）。
4. 不改存储 schema、不改事件类型、不删 `notice` 映射、不动轮询。

## 必读

- `agent-node/agent_node/session_events.py`：`EventStore.session_owner`（`:205-221`）、`snapshot`（`:222-224`）、`events_since`（`:185`）、`SessionEventLog`（`:635+`）
- `agent-node/agent_node/daemon.py`：`:360-372`（创建）、`:883-997`（`_read_session_replay` 全段）
- `agent-node/tests/test_agent_node.py` 里已有的 daemon 构造方式

## 测试（必须新增）

1. **跨重启快照**：临时 DB → 用 epoch A 的 `SessionEventLog` 写入若干帧（含 `turn.started`/`message.assistant.delta`/`turn.ended`）→ 新建一个 epoch B 的 `SessionEventLog`（同一 DB）→ 走 daemon 的 `session.snapshot` 路径（**带 `provider` 字段**）→ 断言返回非空、`epoch == A`、消息正文正确。
2. **默认启用**：不设环境变量时 `AgentNodeDaemon` 的 `_session_event_log` 不为 None；设 `STUDIOLO_SESSION_EVENTS=0` 时为 None。
3. **回归**：`session.events.since` 用显式旧 epoch 仍能补帧；未知 epoch 仍返回 `snapshotRequired`。

## 禁止

1. 不改前端（`src/`）、不改适配器、不改事件路由
2. 不改数据库 schema（`session_events` / `session_event_heads` 保持不变）
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
```
基线：`1 failed, 537 passed`（既有 `alembic` 失败）。失败集合必须不变。

## 交付格式

同以往：改动文件（`文件:行`）、门禁真实输出、与任务书不一致处、中断续跑点。
