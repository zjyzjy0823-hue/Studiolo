# SPEC · 空间视图投射编排对象（S3）

> 前置：S1/S2 已上线（`79a18bf`），空间视图现在画的是真实 Mac mini 和它的会话。
> 本轮把 P4 做的编排对象画上去：**Run = 行星，Task = 卫星，Gate = 该行星的封锁态**。

---

## 1. 投射规则（已定，不要自行改语义）

| 编排对象 | 画成什么 | 依据 |
|---|---|---|
| **Run** | 一颗行星（绕在它实际派发到的节点星上） | Run 是一次"要做的事"，和会话同级 |
| **Task** | 该行星的一颗卫星 | Task 是 Run 的子项，天然是卫星 |
| **Gate（pending）** | 行星 status 变 `gate`（黄色脉冲，同现有待批视觉） | 复用现有 planet gate 态 |
| **Dispatch** | 不单独画 | 信息落在卫星状态里（dispatched/running = 卫星 running） |

**Run 行星不能和会话行星混在一起分辨不清**：行星上加一个 `kind` 字段，UI 上：
- 会话行星：保持现状（agent 头像/工具图标）
- Run 行星：用分支图标（`opus-icons` 里已有 `branch`），名字前缀 `Run · `

## 2. 数据接入

新建 `src/services/orch.ts`（上次随列表页删掉了，这轮只做数据层）：

```ts
export async function listRuns(limit = 50): Promise<OrchRun[]>
export async function getRun(id: string): Promise<OrchRunDetail>
export async function cancelRun(id: string): Promise<void>
export async function decideGate(id: string, decision: 'approve' | 'deny', note?: string): Promise<void>
```

字段以 `backend/app/orch/schemas.py` 为准（**去读**，别猜）。

`UniversePage.vue`：

- 挂载时拉一次 `listRuns()`
- 只对 `status === 'running'` 的 Run 再拉 `getRun(id)` 拿 tasks（最多 10 个，避免刷爆）
- **每 5 秒**刷新一次；页面不可见（`document.hidden`）或组件卸载时停止
- 传进 `buildLiveFleetUniverse(...)` 作为新参数

## 3. 模型改动 `universeModel.ts`

1. `MoonStatus` 从 `'running' | 'idle'` 扩成 `'running' | 'idle' | 'failed' | 'done'`
2. `UniversePlanet` 增加 `kind?: 'session' | 'run'`（缺省 `session`）
3. `buildLiveFleetUniverse(...)` 增加参数 `runs: OrchRunProjection[]`：

```ts
export interface OrchRunProjection {
  id: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'canceled'
  nodeId: string | null
  tasks: Array<{
    key: string
    title: string
    status: string
    attempts: number
    sessionId: string | null
    gateId: string | null
    nodeId: string | null
  }>
}
```

4. Run 行星：
   - `id = 'run:' + run.id`
   - `title`（行星名）= `Run · ` + run.title（超 18 字截断）
   - `status`：有 pending gate → `gate`；run.status==='running' → `running`；否则 `idle`
   - 挂在 `nodeId` 对应的星上；`nodeId` 为空或找不到 → 挂第一颗星
   - `moons`：每个 task 一颗，`name = task.key`、`role = task.title`（截断）、状态映射：
     `running|dispatched → running`、`succeeded → done`、`failed → failed`、其它 → `idle`

## 4. 渲染器改动 `universeCanvasRenderer.ts`

只允许改卫星颜色映射这一处：

| MoonStatus | 颜色 |
|---|---|
| `running` | 现有蓝/活跃色 |
| `idle` | 现有灰 |
| `done` | 绿 |
| `failed` | 红 |

**不要**动其它绘制逻辑（引力井、行星、相机、拖拽）。

## 5. 交互（点开行星）

点 Run 行星 → 现有 popover 里显示：

```
Run · 标题            [状态]
──────────────
任务 3 个 · 尝试 N 次
• label    成功       [打开会话]   ← 有 sessionId 才显示
• build    运行中     [打开会话]
• deploy   等待审批   [批准] [拒绝] ← 有 gateId 才显示
```

- 「打开会话」复用现有 `openSession` + `openNotifiedSession`（S 之前 P4-c 用过同一个入口）
- 「批准 / 拒绝」调 `decideGate`，成功后 3 秒内刷新
- **不允许只改本地状态假装审批成功**（这是当初审出来的假动作）

## 6. 禁止

- ❌ 不改 `backend/**`、`agent-node/**`
- ❌ 不新增依赖、不引入 pinia 之类
- ❌ 不改 `test:fleet` 覆盖的 store 逻辑（`src/stores/fleet.ts` 尽量不动；要动必须说明）
- ❌ 不 commit

## 7. 门禁

```bash
npm run test:fleet        # 95/95
npm run test:font-scale   # 裸 px = 0
npm run build             # 成功
```

## 8. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 投射
- Run→行星 / Task→卫星 各在哪个函数（文件:行号）

## 交互
- 打开会话 / 审批 各调什么（文件:行号）

## 门禁
- 三项实际输出

## 与 SPEC 不一致之处
```
