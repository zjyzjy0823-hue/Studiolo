# V2 M1 Core 开发工作区注册表

数据库迁移：`0029_dev_workspace_registry` 续接 `0028_orch_worktree_receipts`。不将旧运行、节点路径或聊天记录自动认领为开发工作区，不写入推测得出的 checkout 证据。

| 对象 | 身份 / 幂等范围 | 所属与生命周期 |
|---|---|---|
| Project | Core UUID；`(Fleet workspaceId, repoKey)` 唯一 | 仓库身份是已有项目键或用户指定的不透明键，不是 URL 授权；记名称、默认 ref 和允许的现有节点 ID。空列表表示该租户的有效节点。 |
| DevWorkspace | Core UUID；`(Fleet workspaceId, clientKey)` 防重 | 始终属于本租户一个项目；期望 Node、ref/SHA、路径策略与当前代数由 Core 负责。实际路径不是身份，也不由创建请求提供。 |
| Checkout | Core UUID；`(Fleet workspaceId, dispatchId)` 防重 | 一次执行预留一份，不随线上状态变化重用；区分注册目标与 Node 实际提供的证据。不能把已占用的节点 worktree ID 或同一物理目录绑定到另一个 checkout。 |

## Core 接口（已登录账户，独立 Core）

- `POST /api/v1/fleet/dev/projects`：`repoKey,name,defaultBaseRef?,allowedNodeIds?`，同仓和相同定义重复请求返同一行（201→200）；不一致是 409。
- `POST /api/v1/fleet/dev/workspaces`：`projectId,clientKey,name,desiredNodeId,desiredBaseRef?,desiredBaseSha?`，保留初始请求摘要来识别重试。须有明确 SHA 或已确认的 ref（也可来自项目默认）。
- `GET /api/v1/fleet/dev/{projects,workspaces}`：限制页大小、游标；工作区默认只显示活跃，可用 `projectId / includeArchived` 过滤。单条 `GET /projects/{id}, /workspaces/{id}`；`GET /workspaces/{id}/checkouts` 可查历史证据。`isCurrent` 仅说明代数相符且未归档，不证明 checkout 在运行或持有终端。健康和写入许可仍要单独检查。
- `POST /workspaces/{id}/archive` 带 `expectedGeneration` 逻辑关闭，重复归档不会修改归档时刻。不会移动/删除文件、结束进程、清脏状态或丢历史。不提供物理删除接口。
- `POST /workspaces/{id}/renew` 带 `expectedGeneration,desiredNodeId,desiredBaseRef?,desiredBaseSha?`，显式开启一个新的期望代数，也可重新启用已归档工作区。重复相同变更回原结果，旧代数/不一致意图返回 409。该操作不是跨宿主迁移，也不会声称已准备好实体文件。

## 派工集成边界

`app.dev_workspaces.service` 的 `require_active_workspace(..., workspace_generation=, node_id=)`、`bind_checkout(..., workspace_generation=, node_id=, dispatch_id=, requested_base_sha=)`、`record_checkout(db, workspace_id, checkout_id, node_id=, observation=)` 在调用者传入的 Fleet 租户 scope 与事务内工作；若认证已经开启事务，也需调用 `apply_workspace_scope(db.connection())`。服务锁定工作区，负责本事务的校验与 flush，不 commit、不发 RPC。Row Level Security 在 PostgreSQL 强制；查询在 PostgreSQL/SQLite 均显式带租户，项目、工作区的外键还约束租户一致。

1. 上游持久派工先校验尝试并绑定 checkout。状态初始为 `reserved`，没有路径、base 或“已就绪”回执。冻结目标、分支/提交约束与代数。真重新派工使用新 dispatch，不让并发默认共享一个已经写过的 checkout。
2. Node 自己检查本地路径与允许根目录，再回传 `CheckoutObservation`：`workspaceGeneration, observationSeq, state`；ready 要附 `worktreeId, worktreePath, cwd, baseSha`，可额外报告 `headSha, dirty`。Node 身份来自认证过的现有派工路由，不能来自 JSON。**不要**把 API 客户端提供的路径当受信事实；Core 的路径检查/指纹是本节点上的归属证据，不能替代真实路径校验或授予文件访问。
3. 只有当前尝试/租约通过上层权威校验才能进 `record_checkout`。同样的序号及正文只记一次；低序号、不同正文、过期代数、宿主不符、错误提交或另有物理目录所有者均拒绝。就绪回执只确认 checkout 准备，不确认进程或任务完成。失联/阻塞保留旧证据供查阅，不能恢复旧尝试的控制权。无直接 Node 观察写入口，以免绕过尝试和租约。
4. 若注册时只给了 ref，派工前仍应解析并冻结真实 SHA，或者要求 Node 按该 ref 验证后回执；Core 不靠路径或任意未固定的 SHA 推测它一定对应 ref。外部运行权、租约失效、进程恢复、账本/产物保全和实际删除仍由后续集成处理，不靠注册表假定完成。
