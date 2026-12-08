# 开发工单页（Dev Inbox）后端补齐清单

> 对应前端实现：[src/pages/DevInboxPage.vue](../src/pages/DevInboxPage.vue)、[src/services/devHandoff.ts](../src/services/devHandoff.ts)  
> 对应前端设计稿：[dev-inbox-final.html](../design/studiolo-redesign/dev-inbox-final.html)  
> 现有前端服务契约：[src/services/devInbox.ts](../src/services/devInbox.ts)

本文档列出了新版「开发工单」落地前端所需的后端字段与接口增量。**现有接口已覆盖基础建单、状态流转与备注记录；前端已针对尚未落库的增量字段做好无损降级兼容，后端补齐后即可自动激活全部能力。**

---

## 一、现有接口已满足的部分（无需改动）

- 列表分页查询：`GET /api/v1/fleet/dev/inbox/tickets?status=...&cursor=...`
- 工单详情读取：`GET /api/v1/fleet/dev/inbox/tickets/:id`
- 事件/备注历史分页：`GET /api/v1/fleet/dev/inbox/tickets/:id/events?before=...`
- 创建工单：`POST /api/v1/fleet/dev/inbox/tickets`（含 `requestKey` 幂等键、`title`、`description`）
- 新增事件（备注 / 解决 / 重开）：`POST /api/v1/fleet/dev/inbox/tickets/:id/events`（含 `expectedRevision` 乐观锁）
- 固定链接路由：`/dev-inbox?ticket=<uuid>`

---

## 二、需要后端补齐的增量项

### P0（核心交互与展示，直接影响列表和建单体验）

#### 1. 工单类型（`kind` / `type`）
- **设计用途**：新建工单弹出类型选择（Bug 反馈 / 功能设想 / 体验优化 / 其他需求），列表和详情头部展示类型徽章。
- **建议字段**：
  ```ts
  type TicketType = 'bug' | 'feature' | 'improvement' | 'other'
  ```
- **涉及接口**：
  - `POST /tickets` 请求体新增可选字段 `type?: TicketType`（默认 `'other'`）
  - `Summary` 与 `Ticket` 返回体新增 `type: TicketType`

#### 2. 轻量标签（`labels`）
- **设计用途**：列表项标题旁与详情头部显示淡色圆角标签（如 `bug`、`ui`、`mobile`、`os:windows`、`os:macos`、`core`），支持左侧列表按标签快速筛选。
- **建议字段**：
  ```ts
  labels: string[] // 建议单张工单最多 6~8 个，单个长度 <= 32
  ```
- **涉及接口**：
  - `POST /tickets` 请求体新增 `labels?: string[]`
  - `GET /tickets` 新增可选查询参数 `label?: string`、`type?: TicketType`、`q?: string`（关键词搜索）
  - `Summary` 与 `Ticket` 返回体新增 `labels: string[]`
  - `POST /tickets/:id/events` 新增可选事件类型 `kind: 'label_change'`（或独立 PATCH 接口并写入一条时间轴事件，记录新增/移除的标签）

#### 3. 「为什么要开这个工单」结构化动机字段（`rationale`）
- **设计用途**：建单表单与详情正文区明确拆出「背景 / 动机（为什么开单）」和「详细说明 / 复现与预期」两块。
- **建议字段**：
  ```ts
  rationale: string // 可选，最多 2000 字
  ```
- **涉及接口**：
  - `POST /tickets` 新增 `rationale?: string`
  - `Ticket` 返回体新增 `rationale: string`
- **备注**：如果希望保持表结构极简，也可以暂不拆字段，由前端按固定 Markdown 小节写入 `description`；但拆出独立字段后，带到工作区或统计分析时更干净。

---

### P1（三态筛选与列表计数）

#### 4. 新增「处理中（`active`）」状态
- **设计用途**：对应列表顶部 `待处理 (Open)` / `处理中 (Active)` / `已处理 (Closed)` 三态筛选，以及详情页状态图标区分。
- **建议字段与事件**：
  - `TicketStatus`: `'pending' | 'active' | 'resolved'`
  - `EventKind`: 新增 `'start'`（或 `'activate'`），用于从 `pending` 切入 `active`；也可支持 `active -> pending`（退回待处理）与 `active -> resolved`（标记已处理）
  - **注意**：手工或将来联动切入 `active` 仍然**不自动启动 Agent**。

#### 5. 队列各状态计数与人类可读短编号
- **设计用途**：顶部 Tab 直接显示 `待处理 3` / `处理中 1` / `已处理 12`；列表和详情显示 `#104` 短编号（而不是把 36 位 UUID 直接铺在 UI 上）。
- **建议返回**：
  - `Summary` 与 `Ticket` 新增递增整数短编号：`number: number`（同一工作空间/租户内自增，URL 固定链接仍用 `id` 保持稳定）
  - `Summary` 新增 `commentCount: number`（列表项展示备注数）与 `updatedAt: string`、`authorName?: string`
  - `GET /tickets` 响应增加 `counts: { pending: number; active: number; resolved: number }`

---

### P2（详情时间轴里的「提交树 / 工作区联动回溯」）

#### 6. 工单关联的工作区执行与提交回执（只读聚合）
- **设计用途**：在工单详情的时间轴中展示**关联提交树节点**（例如某次从本工单「带到工作区」派发并产生回执的 Commit SHA、工作区名、状态、跳转到该工作区回执的链接）。
- **建议方案**：
  - 派工接口（`createBoundDevRun`）支持可选携带 `sourceTicketId?: string`（仅作关联记录，不自动改变工单状态或由工单触发执行）；
  - 工单时间轴 `GET /tickets/:id/events` 返回中可附带关联事件或独立字段 `linkedCommits` / `linkedRuns`：
    ```ts
    interface TicketLinkedCommit {
      id: string
      sha: string           // 完整 Git SHA
      shortMessage: string  // 提交摘要或任务标题
      workspaceId: string
      workspaceName: string
      generation: number
      status: 'accepted' | 'running' | 'succeeded' | 'failed' | 'unknown'
      observedAt: string
    }
    ```
- **诚实性约束**：未从工作区产生真实回执前，提交树节点为空（不展示伪造 Commit），仅在有真实关联工作区/提交回报时才挂入时间轴。

---

## 三、当前前端降级兼容与落地建议顺序

### 前端已内置的平滑降级策略
- `rationale` 尚未拆列前：前端通过 [devHandoff.ts](../src/services/devHandoff.ts) 将「为什么要开这个工单」与「详细说明」按标准 Markdown 小节写入 `description`，读取时自动拆分展示；后端补齐 `rationale` 字段后自动优先读取结构化字段。
- `type` / `labels` 尚未持久化前：当前会话内新建的工单通过内存轻缓存展示徽章与标签；后端返回 `type`、`labels`、`number`、`authorName` 后自动覆盖生效。
- `active`（处理中）状态尚未上线前：左栏仅展示后端真实支持的 `pending`（待处理）与 `resolved`（已处理）两态，不伪造后端未实现的队列。
- 「带到工作区」动作目前仅在前端暂存草稿并跳转 `/dev-workspaces`，不自动派工、不改写工单状态。

### 推荐后端补齐顺序
1. **先补 P0（`type`、`labels`、`rationale`）+ `number` / `counts`**：完整持久化新版工单列表、二步新建弹窗和详情正文。
2. **再补 P1（`active` 状态与 `commentCount` / `authorName`）**：补全三态筛选与备注作者展示。
3. **最后在「开发工作区」联调阶段补 P2（`sourceTicketId` 与 `linkedCommits`）**：让工单时间轴里的提交树自动挂接工作区真实回执。
