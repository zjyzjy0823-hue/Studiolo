# D03 · 已注册节点的执行宿主路由

**这一阶段只使用项目已允许的 Fleet Node。** Web 可以将已登记的节点选为期望宿主，离线时可以登记工作区，但不能把“已登记”或“在线”当作“可以隔离派工”。新建 / 续期时会显示该节点的 OpenCode 能力；点击提交前再查一次。只投给固定的 `desiredNodeId`，不改用同一项目的其他节点。

## Core 协议

`GET /api/v1/fleet/dev/projects/{projectId}/execution-hosts?provider=opencode[&nodeId=…][&cursor=…&limit=50]`。仅 Core 模式、已认证用户。以项目所属账户和可用节点注册记录为准；有项目白名单时取交集，撤销、删除、其他租户和未允许的节点均不列出。指定不符合条件的节点返回空列表。按节点 ID 翻页。`Cache-Control: no-store`。响应不包含目录、传输端点、令牌或进程信息。

| 状态 | 含义 |
|---|---|
| `offline` | 当前 Core 的 Fleet 实例上没有该注册节点的认证连接，即使数据库里曾记录在线。 |
| `provider_not_ready` | 当前连接没有明确报告这个适配器就绪，或报告相互矛盾。 |
| `capability_missing` | 适配器就绪，但没有同时报告 `orch.worktree.v1` 与 `orch.dispatch.v2`，缺项见 `missingCapabilities`。 |
| `ready` | 注册、项目策略和当前连接的适配器声明符合这个宿主路由。**不证明**模型额度、运行容量、仓库/基线、Core 派工开关，或已有工作树/执行回执。 |

返回的驱动标识为 `registered_node`。连接更换后不继承数据库旧报告。当前连接的心跳如携带适配器列表，会整份替换而非合并；不携带该字段则不改变本次连接上最后一次声明。旧式仅声明能力、不声明状态的节点仍保留原 V1 协议行为，不获得新的受管工作区路由资格。没有 SSH、供应商云 API、容量预留、计费或创建/回收机器操作。

## 执行时核对

1. 队列预留工作树身份后，Core 在每次派送前复核注册、目标节点、工作区代数以及绑定关系。排队时撤权、归档或换代的尝试不会再被发给 Node 准备文件。
2. 正式写入 Fleet 套接字前，在当前连接上再次检查同一个 provider 与两种能力，客户端“曾经看到 ready”不构成运行授权。节点离线时沿用持久队列等待；不会挑选另一台空闲节点。
3. 若此前传送结果不明，之后路由不再可用，保存“结果待核对”与原因；不能据新状态断言此前从未送达。真正启动仍需既有的 checkout 回执、尝试、提交和代数核对。
4. 下线这一批入口，用现有的 `STUDIOLO_ORCH_OUTBOX`/派工开关及旧 Web 版本停止受管工作区的新提交；不删历史工作区或变更已运行会话。这一步不增加数据库迁移。快照基于本 Core 进程的 Fleet Hub；没有把多实例路由、机器容量或迁移包装为已实现。

## 隔离验收

- 后端：`backend/tests/test_dev_execution_hosts.py`、`test_orch_workspace_binding.py`、`test_orch_outbox.py`。用一次性非超级用户、无 BYPASSRLS 的 Postgres 设置 `STUDIOLO_CHAT_RLS_TEST_DATABASE`，测试包含连接替换、真实鉴权/租户边界、混合提供方、心跳降级、未知回执与不外发。
- Web：`npm run build && npm run test:dev-workspaces`。
- 浏览器：`tests/dev-execution-hosts.browser.py`。需要构建后的前端、Chromium、Playwright、已迁移的一次性 `fixture@127.0.0.1/studiolo_m2_*` PostgreSQL、Core 模式、启用测试注册、`STUDIOLO_ORCH_DISPATCH=1`、`STUDIOLO_ORCH_OUTBOX=1`、`SMOKE_CHROMIUM` 指向 Chromium 且 `backend`、`agent-node` 已加入 `PYTHONPATH`。验证正常能力 → 选择模型后心跳降级 → 点击提交无运行记录 → 能力恢复后只给原宿主发一次。Node 的模型目录是测试替身，最后在真正调用模型前有意终止。
- 真实 Linux Node / Git 另用 `scripts/verify-orch-worktrees.py --registered --postgres` 与专属空测试库验证。两类测试都不能代替指定的真实 OpenCode Go 模型、Windows/Android 原生接管或 SSH/临时云机。
