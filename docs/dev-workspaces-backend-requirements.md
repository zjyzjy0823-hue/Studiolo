# 开发工作区（Dev Workspaces）后端补齐清单

> 对应前端实现：[src/pages/DevWorkspacesPage.vue](../src/pages/DevWorkspacesPage.vue)、[DevWorkspaceHall.vue](../src/components/dev-workspaces/DevWorkspaceHall.vue)、[DevWorkspaceStage.vue](../src/components/dev-workspaces/DevWorkspaceStage.vue)、[DevWorkspaceAgentCanvas.vue](../src/components/dev-workspaces/DevWorkspaceAgentCanvas.vue)、[DevWorkspaceInspector.vue](../src/components/dev-workspaces/DevWorkspaceInspector.vue)  
> 对应前端设计稿：[dev-workspaces-graph.html](../design/studiolo-redesign/dev-workspaces-graph.html)  
> 现有前端服务契约：[src/services/devWorkspaces.ts](../src/services/devWorkspaces.ts)、[src/services/devWorkspaceRun.ts](../src/services/devWorkspaceRun.ts)、[src/services/devPlanDraft.ts](../src/services/devPlanDraft.ts)

本文档对照已落地的新版「开发工作区」前端（**第一屏：按项目分块的工作区卡片大厅 → 第二屏：上横向可缩放多 Agent 异形头像画布 + 下左 75% 无框会话/终端主区 / 右 25% 无框属性列**），列出当前已有接口、前端平滑降级现状以及面向多 Agent 并行行动图需要后端补齐的增量项。

---

## 一、现有接口已完整覆盖的部分（无需改动）

- **项目与工作区生命周期**：
  - 列出 / 登记项目（`listDevProjects` / `createDevProject`）
  - 列出 / 登记 / 归档 / 开启新一代工作区（`listDevWorkspaces` / `createDevWorkspace` / `archiveDevWorkspace` / `renewDevWorkspace`）
- **单节点隔离派工与宿主核对**：
  - 宿主可用性核对（`listExecutionHosts`）
  - 绑定工作区与固定提交的单任务派工（`createBoundDevRun` / `getBoundDevRun`）
  - 拆任务草案生成（`generateDevPlanDraft`，返回含 `dependsOn` 和 `acceptanceCriteria` 的任务列表）
- **实态证据与终端**：
  - 实际工作树回执（`listDevCheckouts`）
  - 已登记会话列表与原节点/Core 历史只读摘录（`listWorkspaceSessions` / `getWorkspaceSession` / `readWorkspaceSession`）
  - Web 受控终端租约与输入输出（`workspaceTerminal.ts`）

---

## 二、需要后端补齐的增量项

### P0（支撑第一屏卡片墙与画布持久化）

#### 1. 工作区列表摘要增强（供卡片墙迷你拓扑预览）
- **设计用途**：第一屏每个工作区卡片内展示极简迷你进度/拓扑预览与最新活跃状态，避免进入大厅时 N+1 逐个拉取运行详情。
- **建议字段（`DevWorkspace` 列表返回新增）**：
  ```ts
  latestRunSummary?: {
    runId: string
    stage: 'accepted' | 'worktree_ready' | 'running' | 'succeeded' | 'failed' | 'canceled' | 'unknown'
    activeNodeCount: number
    totalNodeCount: number
    updatedAt: string
  } | null
  ```

#### 2. 工作区行动图持久化（`ActionGraph` / `PlanDraft` 存储）
- **设计用途**：目前 `generateDevPlanDraft` 产生的依赖图只存在前端内存，刷新页面即丢失；新版设计将**多 Agent 行动拓扑图**作为工作区上半区主画布，需要持久保存图节点与连线（即使尚未派工的虚线草稿节点也能保留）。
- **建议结构与接口**：
  - `GET /api/v1/fleet/dev/workspaces/:workspaceId/graph?generation=:gen`
  - `PUT /api/v1/fleet/dev/workspaces/:workspaceId/graph`（保存草稿节点编辑、增删连线、新增单节点）
  ```ts
  interface WorkspaceActionNode {
    id: string
    title: string
    prompt: string
    acceptanceCriteria: string[]
    dependsOn: string[]          // 前置节点 ID 列表（支持多上游汇合）
    agentProvider: 'opencode' | 'hermes' | 'codex' | string
    model?: string | null
    state: 'draft' | 'accepted' | 'worktree_ready' | 'running' | 'succeeded' | 'failed' | 'canceled' | 'unknown'
    dispatchId?: string | null   // 真实派工后绑定
    checkoutId?: string | null   // 真实工作树回执 ID
    sourceTicketId?: string | null
  }
  ```

---

### P1（多 Agent 并行执行与汇总验收）

#### 3. 同一工作区 / 代际下的多节点并行派工与依赖解锁
- **设计用途**：支持从同一起点分叉出多个并行 Agent 行动节点（如同时跑前端修改、接口核对、测试验证），各自拥有独立 `dispatchId` 和独立/隔离工作树回执。
- **涉及接口**：
  - `createBoundDevRun` 支持绑定 `actionNodeId`（将一次派工精确挂到画布上某个节点，而不是全工作区只维护一条匿名任务）
  - 允许多条无互斥依赖的节点同时处于 `accepted` / `running` 状态，分别独立上报 `已接单 / 已执行 / 已收到回执`

#### 4. 汇总验收节点（Fan-in / Join Node）上下文聚合
- **设计用途**：当多条并行分支汇合到下游汇总节点（例如「汇总与验收」）时，节点可读取所有上游 `dependsOn` 节点的回执摘要（`headSha`、改动路径、完成状态），供汇总 Agent 或人工核查。
- **建议字段**：
  - 在下游节点派工时支持携带 `upstreamDispatchIds: string[]`，Core 校验上游均已收到成功回执后放行。

---

### P2（可选：未来若开启「批量派工」）

#### 5. 按依赖图一键批量调度（当前第一版不做，预留扩展）
- **接口预留**：`POST /api/v1/fleet/dev/workspaces/:workspaceId/graph/execute`
- **需要明确的能力**：批量前集中核对每个节点的宿主/目录/模型、DAG 自动按依赖解锁触发、单分支失败策略（`fail_fast` / `continue_independent`）、整批暂停与取消。

---

## 三、当前前端降级兼容说明

- **卡片大厅缩略图**：在后端尚未返回 `latestRunSummary` 前，第一屏卡片仅展示项目/工作区元数据、宿主在线状态、固定基线短 SHA 与示意迷你拓扑，不发 N+1 详情请求。
- **画布节点构建**：当前由该工作区真实已登记的 `WorkspaceSession` 列表、实时运行中的 `OrchRunDetail`、以及前端暂存的工单草稿 / Hermes 单项预填草案动态拼装，绝不伪造未执行的节点或回执。
- **执行回执三阶段**：右侧无框属性列严格区分 `已接单`、`已执行`、`已收到回执`，始终以真实 `OrchRunDetail` 与 `DevCheckout` 回执为准。
