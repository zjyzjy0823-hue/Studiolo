# SPEC · Phase 1-a：Core 建正文表 + 节点批量落库接口

> 范围：**只做 Core 侧**（Alembic 迁移 + ingest 接口 + 后端测试）。
> 不做：节点侧上报（下一轮 P1-b）、RLS 角色拆分（P1-a2）、哨兵测试改写（P1-c）。
> 交付：不 commit。改完自测，按第 6 节报告。

---

## 1. 目标

给 Core 建 6 张正文表，并提供「节点批量上报」接口。这一轮**不改变任何现有读写路径**：客户端仍从节点读历史，节点也还不会调用这个接口。做完以后 Core 具备"能存"的能力，但还"没人存"。

## 2. 现状与约束

| 事实 | 锚点 |
|---|---|
| 当前 Alembic head | `0023_space_sync_candidates` |
| 模型文件 | `backend/app/models.py`（`String(36)` 主键、`DateTime(timezone=True)`、`utcnow`） |
| 节点鉴权 | `sn_live_` token，见 `backend/app/fleet/routes.py` 里 `_fleet_actor` |
| 工作区归属 | 一律从认证后的 `node.workspace_id` / `user` 取，**绝不接受客户端自报 workspace** |
| 现有 Sync v3 | `sync_workspace_state.current_revision` 全局单调，只服务低频 CRUD；**本轮不要碰它、不要把 chat 表接进去** |

## 3. 数据模型（新建 6 张表）

命名与列严格按此执行（新增列可以，但不要改下面这些名字）：

### `chat_sessions`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | String(36) PK | uuid |
| `workspace_id` | FK workspaces.id, ondelete CASCADE | 索引 |
| `node_id` | String(36) | 逻辑引用 `agent_nodes.id`（**不要加外键**，删节点不级联删历史） |
| `provider` | String(20) | hermes / codex / opencode / antigravity / openclaw / dsh |
| `external_session_id` | String(255) | 节点/上游那侧的会话 id |
| `title` | String(200) | 可空 |
| `cwd` | String(1024) | 可空 |
| `status` | String(20) | active / archived |
| `head_epoch` | String(64) | |
| `head_node_seq` | BigInteger | |
| `last_turn_at` | DateTime(tz) | 可空 |
| `created_at` / `updated_at` | DateTime(tz) | |

约束：`UQ(workspace_id, node_id, provider, external_session_id)`；索引 `IX(workspace_id, last_turn_at DESC)`。

### `chat_session_tombstones`

`workspace_id, node_id, provider, external_session_id, deleted_at, deleted_by` —— 复合主键同上四列。
**作用**：节点离线期间产生的事件重连后补传，遇到墓碑直接丢弃，防止已删会话复活。

### `chat_turns`

`id PK, workspace_id, session_id FK chat_sessions.id ON DELETE CASCADE, turn_id String(64), dispatch_id String(36) NULL, participant_id String(64) NULL, source String(20), status String(20), started_at, ended_at NULL, usage_json JSON NULL, error_code String(64) NULL, node_epoch String(64), node_seq BigInteger, created_at`

约束：`UQ(workspace_id, session_id, turn_id)`；索引 `IX(session_id, started_at)`、`IX(workspace_id, dispatch_id)`。

### `chat_messages`

`id PK, workspace_id, session_id FK CASCADE, turn_id String(64) NULL, role String(16), message_key String(128), text TEXT NOT NULL DEFAULT '', thought TEXT NOT NULL DEFAULT '', attachments_json JSON NULL, system_events_json JSON NULL, is_partial Boolean default false, node_epoch String(64), node_seq BigInteger, created_at`

约束：**`UQ(workspace_id, session_id, message_key)`** ← 幂等靠它；索引 `IX(session_id, node_seq)`、`IX(workspace_id, created_at)`。
**本轮不做分区**，只在 spec 里留注释：数据量上来后再按月分区（需要重写迁移）。

### `chat_tool_calls`

`id PK, workspace_id, session_id FK CASCADE, turn_id String(64), call_id String(64), name String(128), status String(20), input_json JSON NULL, output_preview TEXT NULL, output_blob_id String(36) NULL, duration_ms Integer NULL, meta_json JSON NULL, node_epoch, node_seq`

约束：`UQ(workspace_id, session_id, turn_id, call_id)`。

### `chat_checkpoints`

`id PK, workspace_id, session_id FK CASCADE, turn_id String(64), checkpoint_id String(64), cwd String(1024), before_tree String(64) NULL, after_tree String(64) NULL, summary_json JSON NULL, reverted_at NULL, created_at`

约束：`UQ(workspace_id, session_id, checkpoint_id)`。

## 4. 接口：`POST /api/v1/fleet/ingest/batch`

**鉴权**：`sn_live_` 节点令牌（复用既有节点鉴权依赖）。`workspace_id` 只从 token 取；请求体里出现 `workspaceId` 之类未知字段一律 422（`extra="forbid"`），不做静默忽略。

**请求体**（`extra="forbid"`，字段缺失按可选处理）：

```json
{
  "session": {
    "externalSessionId": "local-c355...",
    "provider": "hermes",
    "title": "可选",
    "cwd": "可选",
    "headEpoch": "fa39c5ad...",
    "headNodeSeq": 1234,
    "lastTurnAt": 1796102349145
  },
  "turns": [
    {"turnId": "...", "status": "completed", "startedAt": 1796102158475,
     "endedAt": 1796102349145, "usage": {"in": 6096, "out": 3500}, "source": "prompt",
     "nodeSeq": 1230}
  ],
  "messages": [
    {"messageKey": "…", "turnId": "…", "role": "assistant", "text": "…",
     "thought": "…", "isPartial": false, "nodeSeq": 1231,
     "attachments": null, "systemEvents": null}
  ],
  "toolCalls": [
    {"callId": "…", "turnId": "…", "name": "execute_code", "status": "completed",
     "input": null, "outputPreview": "…", "durationMs": 1200, "nodeSeq": 1232}
  ],
  "checkpoints": [
    {"checkpointId": "…", "turnId": "…", "cwd": "…", "beforeTree": "…", "afterTree": "…"}
  ],
  "deletedSessionIds": ["…"]
}
```

**响应**：

```json
{"sessionId": "<core 侧 chat_sessions.id>", "ackedSeq": 1234,
 "accepted": 12, "duplicates": 3, "tombstoned": false}
```

**行为要求**：

1. **幂等**：同一批重发，`duplicates` 增加、数据不变（靠 `UQ` + `ON CONFLICT DO UPDATE`）。
2. **墓碑优先**：若 `(workspace, node, provider, externalSessionId)` 已存在墓碑，**丢弃本批全部内容**，返回 `tombstoned: true`。
3. `deletedSessionIds` → 写墓碑 + 物理删除该会话的行。
4. `session.headEpoch/headNodeSeq` 只允许前进（`GREATEST(现有, 新值)`），不允许回退。
5. 单批上限 **200 条**（消息/回合/工具调用/检查点各自计数），超出返回 413。
6. 全部写入在**一个事务**里完成；任何一条失败整批回滚。
7. `outputPreview` 超过 8 KiB 截断（附 `…` 标记），不做 blob 转存（那是后续）。
8. 不要引入 N+1：会话与墓碑各查一次，其余用批量 upsert。

## 5. 明确不做（本轮）

- ❌ 不改节点（`agent-node/**` 一行都不动）
- ❌ 不改前端（`src/**`、`src-tauri/**`）
- ❌ 不改 `test_fleet_relay_and_blobs.py` 里的零正文哨兵测试（它现在仍会通过，因为没人调用 ingest）
- ❌ 不启用 RLS（单独一步）
- ❌ 不接 Sync v3、不动 `sync_workspace_state`
- ❌ 不做全文索引、不做分区
- ❌ 不改任何现有 Fleet 路由的行为

## 6. 测试（新建 `backend/tests/test_chat_ingest.py`）

1. 正常一批：会话/回合/消息/工具调用/检查点都落库，字段对得上。
2. 同一批重发：`duplicates` > 0，行数不变。
3. 墓碑：先 `deletedSessionIds` 删，再补传同会话 → 返回 `tombstoned: true` 且不落库。
4. `headNodeSeq` 回退：传更小值，DB 里的值不变。
5. 跨租户：A 节点的 token 上报，B 工作区查不到（用两个用户/工作区夹具）。
6. 超 200 条 → 413。
7. 请求体带 `workspaceId` 字段 → 422（`extra="forbid"`）。

## 7. 验收与报告

```bash
cd backend && ../.venv/bin/python -m pytest tests/test_chat_ingest.py -q
cd .. && ../.venv/bin/python -m pytest backend/tests/ -q   # 不得出现新的失败
```

报告格式：

```
## 改动文件
- <path> (+N/-M)

## 迁移
- revision id / down_revision

## 接口
- 文件:行号

## 测试
- test_chat_ingest.py：N passed
- backend 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
- （无则写"无"）
```

额度耗尽时：保留改动，不要 revert，写清完成到哪一步。
