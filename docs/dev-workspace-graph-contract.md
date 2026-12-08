# 工作区行动图与工单回链

**存草稿不派工；只有人用已有 Core 登录会话确认单个任务才生成运行。** 下列接口的数据属于已鉴权租户，路径中的 workspace ID 指开发工作区，不是租户。归档或换代保留旧图只读。不调整任何正式开关。

## 草稿

- GET `/api/v1/fleet/dev/workspaces/{id}/graph?generation=N`。未保存过的有效代数返回 `revision: 0, nodes: []`。未来代数或他人空间返回 404。
- PUT 同一路径，body 为 `{generation,expectedRevision,nodes}`。初次保存传 0。节点要求 UUID、标题、prompt；支持 `acceptanceCriteria,dependsOn,agentProvider,model,sourceTicketId`。Core 校验来源属同一租户、引用有效且无环，不接受 state/runId/dispatchId 等证据字段。最大 64 节点。返回新 revision；409 时重读，不覆盖他人的编辑。已绑定节点不可删改，不影响其它草稿节点。
- 列表 `latestRunSummary` 只计算当前代真实已创建的运行。没有运行时返回 null；没有草稿或实际依赖则不画虚构依赖。activeNodeCount 只统计正在运行的任务，totalNodeCount 包含本代草稿节点与未挂图的独立任务。
- 普通 Hermes 可被单独授权提议草稿。数据模型和投影共用，不带执行授权；不需要启用隔离 planner。

## 人工确认与重试

已有 `POST /api/v1/fleet/orch/runs` 的工作树任务新增 `actionNodeId,graphRevision`（缺一不可）。一笔确认只允许一个无前置节点、一个 clientRunKey；提交的标题、prompt 和已指定的 provider/model 必须与当前保存节点一致。执行目录、目标宿主、隔离、固定基线、Node 证据和交付 fence 沿用派工路径。Core 在同一事务保存运行、任务、来源关联与发件箱。相同键/相同请求返回原 run；改内容 409 `run_idempotency_conflict`，不同键再次确认同一节点也拒绝，不会另派。

迁移前的已绑定运行没有请求摘要，无法可靠重建原始请求；若收到此类回放，返回 409 `legacy_run_receipt_only`。**请按已有运行 ID 或精确会话链接核对原回执，不要更换请求键重发。** 未绑定开发工作区的旧编排仍按原契约工作。

## 证据

工单关联 `linkedRuns`（最近 100 次确认）提供工作区、代数、行动节点、runId、taskId，以及每次尝试的 dispatchId、checkoutId 与状态。精确链接用 `GET /workspaces/{id}/sessions/{dispatchId}` 读取，工作树可用 `GET /workspaces/{id}/checkouts?dispatchId=…` 核对；**无则无**，不回退另一条。任务未启动时可能没有可读会话。

“已接单”表示 Core 登记了运行；“工作树已准备”不代表开始执行；有真实 Node start 才能标记已开始；仅匹配该次尝试的已确认 Node 最终报告才返回 `receiptReceived: true`。准备失败、取消、交付不确定不得被当成 Node 的完成回执。`headSha` 仅来自该 checkout 高于首次准备的真实 Git 观测，且与基线不同；null 表示没有新提交证据，成功报告本身也不是 Git 提交证明。

当前 Node 协议只上报首次准备的基线，不采集执行后的 Git HEAD；在这版中，真实执行报告可以显示，新提交 SHA 通常应为空。未将模型回答中的字符串当成 Git 证据。
