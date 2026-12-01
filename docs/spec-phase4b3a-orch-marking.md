# SPEC · Phase 4-b3a：给编排会话打标（只改 backend）

> 前置：P4-a/b1/b2 已上线。agy 复核后确认：**节点本来就会给每次派发新建独立会话**，
> 真正缺的是「标出来」——现在三个编排会话标题全叫 `Hermes (Projects)`，和日常聊天分不出来。
> 依据：`docs/` 无；结论与 `文件:行号` 见本轮 spec 的引用（已实测：3 次派发 = 3 个会话，各 2 条消息）。

---

## 1. 目标

让 Core 能一眼区分"这是编排派出去的会话"和"这是我自己聊的"：

1. `chat_sessions` 增加 `kind`（`chat` / `orch`）与 `origin_dispatch_id`
2. 上报时带上 `dispatchId` → Core 自动标 `kind='orch'`
3. 会话列表默认**不显示**编排会话（可选显示）
4. `chat_turns.dispatch_id` 这个早就存在的列，终于被填上

## 2. 迁移 `0027_chat_session_origin`

```sql
ALTER TABLE chat_sessions ADD COLUMN kind VARCHAR(20) NOT NULL DEFAULT 'chat';
ALTER TABLE chat_sessions ADD COLUMN origin_dispatch_id VARCHAR(36) NULL;
CREATE INDEX ix_chat_sessions_workspace_kind ON chat_sessions (workspace_id, kind);
```

- 约束：`kind IN ('chat','orch')`（用 CheckConstraint，别只在代码里校验）
- 已有行默认 `chat`，不需要回填
- SQLite 上同样能跑（Alembic 的 batch 模式或直接 ALTER）

## 3. 上报契约扩展（向后兼容）

`POST /api/v1/fleet/ingest/batch` 的 `session` 里新增**可选**字段：

```json
"dispatchId": "<uuid>|null"
```

- 有 `dispatchId` 且非空 → 该会话 `kind='orch'`、`origin_dispatch_id=dispatchId`
- 没有 → `kind` 保持默认 `chat`
- **不要**因为老节点不发这个字段就报错（`extra="forbid"` 已经在，但这是新增可选字段，要给默认 `None`）
- 同一会话后续批次**不带** `dispatchId` 时，不能把已有的 `orch` 改回 `chat`（只升级，不降级）

同时：写这个会话的 `chat_turns` 时，若该会话 `kind='orch'` 且 turn 的 `dispatch_id` 为空 → 填成 `origin_dispatch_id`。

## 4. 列表过滤

两处都要改：

| 位置 | 行为 |
|---|---|
| `backend/app/fleet/chat_history.py` 的 `list_sessions(db, node)` | 默认只返回 `kind='chat'`；增加关键字参数 `include_orch: bool = False` |
| `routes.py` 的 `sessions.list` 兜底路径 | 从请求帧读 `includeOrch`（布尔，缺省 false）并透传 |

**不要**动 `chat_history.page_history` / `build_snapshot`——按 id 查单个会话时，编排会话也要能打开（看板要用）。

## 5. 禁止

- ❌ 不改 `agent-node/**`（标题和 dispatchId 由 P4-b3b 做）
- ❌ 不改 `src/**`
- ❌ 不删任何会话（编排会话要长期保留做审计）
- ❌ 不改 `chat_ingest.py` 里 P1 的幂等/墓碑逻辑
- ❌ 不 commit

## 6. 测试 `backend/tests/test_chat_origin.py`

1. 上报带 `dispatchId` → `kind='orch'`、`origin_dispatch_id` 落库
2. 上报不带 → `kind='chat'`
3. 先 orch 后不带 dispatchId 的同会话重发 → `kind` 仍是 `orch`（不降级）
4. 该会话的 turn 被填上 `dispatch_id`（原本为空时）
5. `list_sessions` 默认不含 orch；`include_orch=True` 时包含
6. 按 id 查快照/历史时 orch 会话仍可读
7. 老节点（不传 dispatchId）行为完全不变——现有 `test_chat_ingest.py` 18 例必须全绿

## 7. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 迁移
- revision / down_revision；SQLite upgrade+downgrade 是否通过

## 契约
- 请求体新增字段与默认值

## 测试
- test_chat_origin.py：N passed
- test_chat_ingest.py：18 passed（必须）
- backend 全量：N passed / N failed

## 与 SPEC 不一致之处
```
