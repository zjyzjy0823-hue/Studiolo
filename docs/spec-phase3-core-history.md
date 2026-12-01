# SPEC · Phase 3：节点离线时由 Core 回答历史（P3-v1）

> 前置：P1（存正文 + RLS）、P2（历史回填，353 回合已入库）都已完成。
> 本轮只做**后端**：节点不可用时，让 Core 用自己的 `chat_*` 表回答「会话列表 / 历史 / 翻页 / 快照」。
> 节点在线时行为**一个字都不变**——这是本轮的硬约束。

---

## 1. 为什么这么做

用户现在打开旧会话，客户端是去**问节点**的。节点一离线（Mac 关机、断网），历史就打不开，明明 Core 里已经有一份。

所以：**节点在线 → 走原路（零风险）；节点不可用 → Core 兜底。** 客户端不需要改（它只是收响应），新客户端可以通过 `core.history.v1` 能力位知道自己能拿到兜底数据。

## 2. 现有锚点（已核实）

| 东西 | 位置 |
|---|---|
| REST 快照代理（已有） | `backend/app/fleet/routes.py:311` `POST /nodes/{node_id}/session/snapshot` → `_session_replay_rpc(...)` |
| REST 翻页代理（已有） | `routes.py:319` `POST /nodes/{node_id}/session/older` |
| WS 命令白名单 | `backend/app/fleet/hub.py:22`（`sessions.list`）、`:48`（`session.history`） |
| 能力位下发 | `hub.py:170` `{"type": "Ready", "serverCapabilities": [SESSION_EVENTS_V1]}` |
| 节点侧 history 实现（要对齐的契约） | `agent-node/agent_node/daemon.py:1857-1948` |
| 消息字段（客户端实际读的） | `id / role / text / thought / toolCalls[] / attachments[] / turnId`；见 `session_events.py:578,604,610` 与 `src/stores/fleet.ts:2552-2585` |
| 客户端读快照的地方 | `src/stores/fleet.ts:4018-4080`（读 `hasMoreBefore` / `beforeCursor`） |
| 租户隔离 | `backend/app/tenancy.py` 的 `workspace_scope`；**不包 scope 时 `chat_*` 一律 0 行**（RLS fail-closed） |

## 3. 新模块 `backend/app/fleet/chat_history.py`

纯读函数，全部要 `with workspace_scope(workspace_id):` 包住。**这是本轮最容易翻车的地方**：忘了包 scope，测试全绿（SQLite 无 RLS）、线上一片空白。

### 3.1 `list_sessions(db, node) -> list[dict]`

从 `chat_sessions` 取该节点所有会话，按 `last_turn_at DESC`（空的排最后），字段对齐节点 `sessions.list` 的形状（`provider` / `sessionId`（= `external_session_id`）/ `title` / `cwd` / `updatedAt`）。其余键按节点返回补充，缺的给合理默认（`running: false`、`pending: 0`）。

### 3.2 `page_history(db, session, *, limit, before_cursor) -> dict`

- `limit`：默认 50，夹在 `[1, 200]`
- `before_cursor`：Core 自有格式 `c1:<nodeSeq>`；`None` 表示取最新一页
- 取 `chat_messages`（按 `node_seq ASC`），`before_cursor` 给了就只取 `node_seq < seq`
- 每条映射成：
  ```json
  {"id": "...", "role": "user|assistant", "text": "...", "thought": "...",
   "toolCalls": [...], "attachments": [...], "turnId": "...", "nodeSeq": 123}
  ```
  - `toolCalls`：从 `chat_tool_calls` 按 `turn_id` 取，映射成 `{callId, name, status, input, outputPreview, durationMs}`；**没有就给 `[]`**，不要 `null`
  - `attachments`：`chat_messages.attachments_json` 原样，没有给 `[]`
- `hasMoreBefore`：`min(node_seq)` 之前还有没有行
- `beforeCursor`：本页最小 `node_seq` 包成 `c1:<seq>`；没有更多时给 `null`
- 返回 `{"messages": [...], "hasMoreBefore": bool, "beforeCursor": str|null, "historySource": "core"}`

### 3.3 `build_snapshot(db, session, *, limit=50) -> dict`

节点快照的等价物，够客户端渲染就行：

```json
{"messages": [...最近 limit 条...], "running": false, "runId": null,
 "hasMoreBefore": true|false, "beforeCursor": "c1:<seq>"|null,
 "historySource": "core", "todos": null}
```

**不要**伪造 `running: true`——Core 不知道节点在跑什么，只能说"我看到的是静止的"。

### 3.4 游标兼容

- 收到 `c1:` 前缀 → 按上面语义处理
- 收到**非** `c1:` 前缀（多半是节点签的 hash 游标）→ 返回
  `{"messages": [], "hasMoreBefore": false, "beforeCursor": null, "cursorExpired": true, "historySource": "core"}`
  让客户端重来，不要试图解释别人的游标

## 4. 接线：什么时候走 Core

判据只有一条：**目标节点当前是否在线**（hub 里有在线连接表，已有 `fleet_hub`）。

| 入口 | 节点在线 | 节点离线 |
|---|---|---|
| `POST /nodes/{id}/session/snapshot` | 原路（`_session_replay_rpc`） | `build_snapshot(...)` |
| `POST /nodes/{id}/session/older` | 原路 | `page_history(...)` |
| WS `session.history` | 原路中继 | Core 直接回 `SessionHistory`（帧字段同节点：`provider/sessionId/messages/hasMoreBefore/beforeCursor` + `historySource`） |
| WS `sessions.list` | 原路中继 | Core 直接回 `list_sessions` 的形状 |

补充规则：

- 请求体里若显式带 `"source": "core"`，**即使节点在线也走 Core**（给以后主读切换留口子，也是本轮唯一的测试入口）。
- 节点在线但那条 RPC 超时/报错时**不要**自动降级（避免掩盖真实故障），只在节点**离线**或显式 `source=core` 时兜底。
- 兜底响应里必须带 `"historySource": "core"`，前端可据此显示"归档副本"角标（前端本轮不改，字段先备好）。

## 5. 能力位

`hub.py:170` 的 `Ready` 帧加 `"core.history.v1"`：

```python
{"type": "Ready", "serverCapabilities": [SESSION_EVENTS_V1, "core.history.v1"]}
```

## 6. 禁止

- ❌ 不改 `agent-node/**`、`src/**`、`tests/fleet.test.mjs`
- ❌ 不改 P1/P2 的写入路径（`chat_ingest.py` 一行不动）
- ❌ 不在 `chat_*` 上做任何写操作（本轮纯读）
- ❌ 不接 Sync v3、不动 `sync_workspace_state`
- ❌ 节点在线时的行为不得有任何变化（含响应字段顺序之外的差异）
- ❌ 不 commit

## 7. 测试 `backend/tests/test_chat_history.py`

SQLite 下跑（RLS 不生效，但映射和分页都能验）：

1. 没有消息 → `messages=[]`、`hasMoreBefore=false`、`beforeCursor=null`
2. 30 条消息，`limit=10` → 返回最新 10 条、`hasMoreBefore=true`
3. 用返回的 `beforeCursor` 再取 → 取到更早 10 条，无重叠
4. 一直翻到底 → `hasMoreBefore=false`、`beforeCursor=null`
5. 传一个节点格式的游标（不含 `c1:`）→ `cursorExpired=true` 且 `messages=[]`
6. `toolCalls` 挂到正确的回合上，没有时是 `[]` 不是 `null`
7. `attachments` 缺省是 `[]`
8. `list_sessions` 按 `last_turn_at` 倒序，空值排最后
9. `source=core` 时即使节点在线也走 Core（mock 掉 hub 的在线表）
10. 节点离线 + 老客户端（不知道 `historySource`）→ 响应里多余字段不影响原有键

## 8. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 接线点
- routes.py:行号 / hub.py:行号

## 契约
- 一页真实响应示例（脱敏）

## 测试
- test_chat_history.py：N passed
- backend 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
