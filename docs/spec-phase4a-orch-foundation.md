# SPEC · Phase 4-a：编排底座（Run / Task / Dispatch / Gate）

> 前置：P1（正文入 Core + RLS）、P2（历史回填）、P3（Core 兜底读）都已完成。
> 设计依据：`docs/architecture-foundation-2026-11-30.md` §3.3 与 §4（agy 已评审）。
> **本轮只做 Core 侧的数据模型 + 状态机 + API，不派发给节点**（派发是 P4-b）。

---

## 1. 目标

把"要干的活"变成有编号、有状态、可查询、可转手的单据：

```
Run      一次跨节点/多步骤的目标（持 DAG + 总预算）
 └ Task  可独立重试的业务工作单元（depends_on 表达顺序）
    └ Dispatch  某个节点上的一次执行尝试（带租约）
 └ Gate  需要人拍板才能继续的闸门
```

本轮做完以后：能建 Run、能看整棵树、能取消、租约到期能自动回收重试——**但还没有节点去执行**（`dispatch` 会停在 `queued`）。P4-b 才接执行。

## 2. 数据模型（新迁移 0026）

四张表，全部带 `workspace_id` 并**开 RLS**（照抄 `0025_chat_rls.py` 的写法：`ENABLE` + `FORCE` + policy `current_setting('app.workspace_id', true)`，SQLite 上 no-op）。

### `orch_runs`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | String(36) PK | |
| `workspace_id` | FK workspaces.id CASCADE | 索引 |
| `initiator_user_id` | Integer FK users.id | 谁发起的 |
| `title` | String(200) | 必填 |
| `client_run_key` | String(120) NULL | 调用方幂等键 |
| `project_key` | String(120) NULL | 仓库/项目标识 |
| `status` | String(20) | `queued / running / succeeded / failed / canceled` |
| `budget_json` | JSON NULL | `{maxDispatches, maxSeconds}` 之类，先只存不强制 |
| `summary_json` | JSON NULL | 结束时的统计（float 别放进这里） |
| `created_at` / `updated_at` / `finished_at` | DateTime(tz) | |

约束：`UQ(workspace_id, client_run_key)`（`client_run_key` 非空时）；索引 `IX(workspace_id, status, created_at)`。

### `orch_tasks`

`id PK, workspace_id, run_id FK orch_runs.id CASCADE, task_key String(64), title String(200), depends_on_json JSON (string[]), provider String(20) NULL, isolation String(20) default 'worktree', status String(20), max_attempts Integer default 2, attempts Integer default 0, payload_json JSON NULL, result_json JSON NULL, error_code String(64) NULL, session_id String(255) NULL, created_at, updated_at, finished_at`

- `status`：`pending / ready / dispatched / running / succeeded / failed / skipped / canceled`
- 约束：`UQ(workspace_id, run_id, task_key)`；索引 `IX(run_id, status)`

### `orch_dispatches`

`id PK, workspace_id, run_id, task_id FK orch_tasks.id CASCADE, attempt Integer, node_id String(36), provider String(20), session_id String(255) NULL, worktree_id String(64) NULL, status String(20), lease_expires_at DateTime(tz) NULL, started_at, ended_at, error_code String(64) NULL, result_json JSON NULL, created_at`

- `status`：`queued / leased / running / succeeded / failed / expired / canceled`
- 索引：`IX(workspace_id, status)`、`IX(node_id, lease_expires_at)`、`IX(task_id, attempt)`

### `orch_gates`

`id PK, workspace_id, run_id, task_id NULL, kind String(20), risk String(20), summary String(500), payload_json JSON NULL, status String(20) default 'pending', decision_by Integer NULL, decision_note String(500) NULL, expires_at DateTime(tz) NULL, created_at, decided_at NULL`

- `status`：`pending / approved / denied / expired`
- 索引：`IX(run_id, status)`、`IX(workspace_id, status, created_at)`

## 3. 状态机（必须在代码里显式白名单，不许自由跳）

```
Run:      queued → running → succeeded | failed | canceled
          queued → canceled
Task:     pending → ready → dispatched → running → succeeded | failed
          pending/ready/dispatched/running → canceled
          failed → ready（只要 attempts < max_attempts，重试）
          pending → skipped（依赖里有人 failed/canceled 且非必需）
Dispatch: queued → leased → running → succeeded | failed
          leased/running → expired（租约超时）
          → canceled
Gate:     pending → approved | denied | expired
```

**推进规则**（Core 侧，纯数据库逻辑）：

1. Task 建出来是 `pending`；一轮"评估"把 `depends_on` 全部 `succeeded` 的 pending 任务变成 `ready`。
2. 有任一 `ready` 任务且 Run 还是 `queued` → Run 变 `running`。
3. 所有 Task 终态（succeeded/skipped/canceled）且无 failed → Run `succeeded`；有 failed → Run `failed`。
4. `cancel` 一个 Run：所有非终态 Task 与 Dispatch 一起 `canceled`，Run `canceled`。
5. 租约过期（`lease_expires_at < now()` 且状态在 `leased/running`）：Dispatch → `expired`，Task 回 `ready`（`attempts += 1`）；`attempts >= max_attempts` 时 Task → `failed`。

每一步状态变更都要写 `updated_at`，并在 `result_json`/`error_code` 里留下原因。

## 4. API（都在 `/api/v1/fleet/orch` 下，JWT 鉴权 + `workspace_scope`）

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/runs` | 建 Run + 内联 tasks（`tasks: [{key,title,dependsOn,provider,isolation,payload}]`）。同 `client_run_key` 重发返回已存在的 Run（200，不是 409） |
| GET | `/runs` | 列 Run（`status` / `limit` / `cursor` 过滤，按 `created_at DESC`） |
| GET | `/runs/{id}` | Run 树：run + tasks + 每个 task 的 dispatches + gates |
| POST | `/runs/{id}/cancel` | 取消（已终态时 200 且 `changed=false`） |
| POST | `/gates/{id}/decide` | `{decision: "approve"|"deny", note?}`；非 pending 返回 409 |

响应统一 camelCase（项目里 REST 的风格）。

**校验**：`dependsOn` 里出现不存在的 task key → 422；成环 → 422（用拓扑排序检测，不要只在运行时才发现）。

## 5. 租约回收

Core 侧一个轻量后台任务（不是新进程，`asyncio` 任务即可，启动在 app lifespan）：

- 每 30 秒扫一次 `orch_dispatches where status in ('leased','running') and lease_expires_at < now()`
- 按 §3 第 5 条处理
- **必须可重入**（重复跑结果一样），且**单实例**（多 worker 时用 `SELECT ... FOR UPDATE SKIP LOCKED`）

本轮的 dispatch 永远是 `queued`（没人领），所以这条路径要靠测试覆盖，不能靠线上验证。

## 6. 禁止

- ❌ 不派发给节点（不碰 `fleet_commands`、不新增 WS 命令）
- ❌ 不改 `agent-node/**`、`src/**`、`tests/fleet.test.mjs`
- ❌ 不改 P1/P2/P3 的任何表与代码路径
- ❌ 不下线旧 `agents` / `agent_tasks`（P4-d 的事）
- ❌ 不做前端
- ❌ 不 commit

## 7. 测试 `backend/tests/test_orch.py`

1. 建 Run + 3 个串行 Task → 第一个 `ready`、其余 `pending`
2. 同一 `client_run_key` 重发 → 同一个 Run，不新增行
3. 依赖成环 → 422
4. `dependsOn` 指向不存在的 key → 422
5. 把 Task1 置 `succeeded` → Task2 自动 `ready`（评估函数幂等，跑两次结果一样）
6. 全部 Task `succeeded` → Run `succeeded`
7. 任一 Task `failed` 且无重试余量 → Run `failed`
8. 取消 Run → 所有非终态 Task/Dispatch 变 `canceled`，重复取消 `changed=false`
9. 租约过期 → Dispatch `expired`、Task 回 `ready`、`attempts=1`；再过期一次且 `attempts>=max_attempts` → Task `failed`
10. Gate：`approve` 后再 `decide` → 409
11. 越权：用户 B 看不到用户 A 的 Run（RLS + workspace 过滤双重保证）

## 8. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 迁移
- revision / down_revision；SQLite 上 upgrade+downgrade 是否通过

## 状态机
- 白名单表位置（文件:行）

## 测试
- test_orch.py：N passed
- backend 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
