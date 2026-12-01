# SPEC · Phase 1-a2：chat_* 表的行级隔离（RLS + 租户上下文）

> 前置：Phase 1-a 已提交（`121ad5c`，6 张 `chat_*` 表 + `ingest/batch`）。
> 本轮目标：**让「漏写 workspace_id 过滤」从"泄露数据"退化成"查不到数据"**。

---

## 1. 环境事实（已核实，别再查一遍）

| 事实 | 值 |
|---|---|
| 生产库 | PostgreSQL 16，`studiolo` 角色（**非 superuser、无 CREATEROLE、无 BYPASSRLS**） |
| 生产库 head | `0023_space_sync_candidates`（**0024 还没上**，`chat_*` 表在生产库里还不存在） |
| 现状 RLS | 全库 0 张表开启 |
| 表属主 | 都是 `studiolo`（迁移由它跑） |
| 沙箱限制 | Codex 沙箱连不到 PG，**PG 验证由主 agent 做**，你只需保证 SQLite 侧不回归 |

**因此：本轮不建新角色**（没权限）。用 `FORCE ROW LEVEL SECURITY` 让属主自己也被策略约束。
真正的角色拆分（`studiolo_app` DML-only）留成一份可选 SQL，等有 superuser 权限时执行。

## 2. 新增迁移 `0025_chat_rls`

对 6 张表（`chat_sessions` / `chat_session_tombstones` / `chat_turns` / `chat_messages` / `chat_tool_calls` / `chat_checkpoints`）逐个：

```sql
ALTER TABLE <t> ENABLE ROW LEVEL SECURITY;
ALTER TABLE <t> FORCE ROW LEVEL SECURITY;
CREATE POLICY <t>_workspace_isolation ON <t>
  FOR ALL
  USING (workspace_id = current_setting('app.workspace_id', true))
  WITH CHECK (workspace_id = current_setting('app.workspace_id', true));
```

要点：

- `current_setting(..., true)`（`missing_ok`）在未设置时返回 `NULL` → 比较结果为 `NULL` → **一行都取不到**，这是刻意的 fail-closed。
- 必须能在 **SQLite 上 no-op**（测试全跑 SQLite）：迁移里判断 `op.get_bind().dialect.name == "postgresql"`，非 PG 直接 `return`。
- `downgrade()` 要 `DROP POLICY` + `DISABLE ROW LEVEL SECURITY`。
- 把「可选角色拆分」写成 `backend/scripts/pg_rls_role_split.sql`（带注释：需要 superuser 执行），不进迁移。

## 3. 租户上下文 `backend/app/tenancy.py`（新文件）

```python
current_workspace: ContextVar[str | None] = ContextVar("current_workspace", default=None)

@contextmanager
def workspace_scope(workspace_id: str) -> Iterator[None]:
    token = current_workspace.set(str(workspace_id))
    try:
        yield
    finally:
        current_workspace.reset(token)
```

再注册一个 SQLAlchemy 会话事件：

```python
@event.listens_for(Session, "after_begin")
def _apply_workspace_scope(session, transaction, connection) -> None:
    workspace_id = current_workspace.get()
    if workspace_id is None:
        return                       # 不设 GUC：chat_* 走 fail-closed，其它表不受影响
    if connection.dialect.name != "postgresql":
        return                       # SQLite 无 RLS
    connection.exec_driver_sql("SELECT set_config('app.workspace_id', %s, true)", (workspace_id,))
```

约束：

- 事件必须**幂等**：同一事务里多次 `after_begin` 不会报错。
- 不要吞异常，也不要在这里开新连接。
- `set_config(..., true)` 是 `SET LOCAL` 语义，事务结束自动失效 —— 连接池复用不会串租户。

## 4. 接入点

`backend/app/fleet/chat_ingest.py` 的 `ingest_batch()` 内，**在任何 chat_* 读写之前**：

```python
with workspace_scope(node.workspace_id):
    ... 原有逻辑 ...
```

`routes.py` 的 handler 不需要改（`db.commit()` 仍在 scope 外也可以，但为稳妥把 `ingest_batch` 内部 commit 也行——**不许改 `get_db` 的行为**）。

另外在 `ingest_batch` 入口加一句防御：若 `current_workspace.get() != node.workspace_id` 直接 `raise RuntimeError`（说明调用方忘了包 scope）。

## 5. 测试 `backend/tests/test_chat_rls.py`

SQLite 下全部 `pytest.skip("RLS 只在 PostgreSQL 生效")`，只保留一条：**ingest 在有 scope 时行为不变**（跟 P1-a 的用例等价，防止我把 scope 接错）。

真正验证在 PG 上由主 agent 跑，你只需保证：

- `ingest_batch` 仍然通过（P1-a 的 18 个用例全绿）
- 迁移在 SQLite 上 `upgrade head` / `downgrade -1` 能跑通

## 6. 禁止

- ❌ 不改 `agent-node/**`、`src/**`、`tests/fleet.test.mjs`
- ❌ 不建数据库角色、不改 `docker-compose` / `.env*` / `launchctl` 脚本
- ❌ 不对 **非 chat_\*** 的表开 RLS（工作区、用户、fleet 等一律不碰）
- ❌ 不改 P1-a 已有的表结构、约束、接口契约
- ❌ 不 commit

## 7. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 迁移
- revision / down_revision；SQLite 上 upgrade+downgrade 是否通过

## 策略
- 6 张表的 policy 名字列表

## 接入点
- chat_ingest.py:行号（with workspace_scope 的位置）

## 测试
- test_chat_rls.py：N passed / M skipped
- test_chat_ingest.py：18 passed（必须仍全绿）

## 与 SPEC 不一致之处
```
