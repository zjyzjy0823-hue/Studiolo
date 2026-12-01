# SPEC · Phase 4-c：编排看板（前端）

> 前置：Core 侧编排接口已上线（`/api/v1/fleet/orch/*`），节点会打标 `[orch:…]` 并把编排会话从侧栏隐藏。
> 本轮给它们一个「现形」的地方：一个能看 Run / Task / Dispatch / Gate 的页面。

---

## 1. 目标

新增一个页面 `编排`（Orch）：

1. **列表**：所有 Run（标题、状态、创建时间、进度 `3/5 任务完成`），按创建时间倒序
2. **详情**：选中一个 Run，显示它的 Task 树（按 `dependsOn` 的拓扑序），每个 Task 显示状态、尝试次数、绑定的 provider、当前 Dispatch 的会话
3. **动作**：
   - 取消 Run
   - Gate 审批（approve / deny + 备注）
   - **打开会话**：跳到那个 Task 的派发会话（复用现有"打开某个会话"的机制，见 §3）
4. **刷新**：进入页面拉一次；有 Run 处于 `running` 时每 5 秒轮询一次详情（只轮询当前选中的那个）；切走页面停止

## 2. 接口（已上线，直接调）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/fleet/orch/runs?status=&limit=` | 列表 |
| GET | `/api/v1/fleet/orch/runs/{id}` | 详情（run + tasks + dispatches + gates） |
| POST | `/api/v1/fleet/orch/runs/{id}/cancel` | 取消 |
| POST | `/api/v1/fleet/orch/gates/{id}/decide` | `{decision: "approve"|"deny", note?}` |

响应是 camelCase。字段以 `backend/app/orch/schemas.py` 为准（**去读它**，别猜）。

鉴权：现有 `src/api/client.ts` 的封装（JWT）。

## 3. 复用现有的，不要另造

- **页面骨架**：照 `src/pages/AutomationPage.vue` 或 `DevicesPage.vue` 的结构（`OpusShell` 内的页面、标题栏、空状态、加载/错误态）
- **导航注册**：`src/components/layout/opusNavigation.ts` 里的 `libraryItems` + `src/App.vue` 的 import 与渲染分支（这个项目**没有 vue-router**，是状态切换）
- **样式**：只用现有 CSS 变量与 `Opus*` 组件；**禁止写裸 `font-size: Npx`**（仓库有 `npm run test:font-scale` 门禁，新写的裸 px 会让它变红）
- **"打开某个会话"**：先 `grep -rn "setActivePage\\|activePage\\|ChatPage" src/App.vue` 和 `src/stores/fleet.ts` 里现成的打开逻辑，**复用同一个入口**；不要自己发明跳转

## 4. 状态与交互细节

- 状态徽标颜色：`succeeded` 绿、`failed` 红、`running`/`dispatched` 蓝、`pending`/`ready` 灰、`canceled` 中灰、`expired` 橙
- 任务卡片上要能看到：`key`、`title`、状态、`attempts/maxAttempts`、provider、有无 dispatch（有就显示会话短 id + 「打开会话」）
- Gate 有 `pending` 时，在 Run 详情顶部显示一条醒目提示条（「等待你批准」），点击展开审批
- 空状态：没有 Run 时给一句「还没有编排任务」+ 说明（现在只能通过 API 创建）
- 出错：接口失败显示可读错误 + 重试按钮，不要白屏

## 5. 禁止

- ❌ 不改 `backend/**`、`agent-node/**`
- ❌ 不做「创建 Run」的表单（下一轮）
- ❌ 不引入新依赖（不加状态管理库、不加 UI 库）
- ❌ 不改 `src/stores/fleet.ts` 的核心逻辑（只在必要时加一个导出；改了要说明）
- ❌ 不 commit

## 6. 门禁（跑完自己跑，把输出贴进报告）

```bash
npm run test:fleet        # 现有套件必须全绿
npm run test:font-scale   # 裸 px 必须 0
npm run build             # 必须成功
```

## 7. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 页面入口
- 导航项在哪里注册（文件:行号）

## 复用点
- 打开会话用的是哪个现有函数（文件:行号）

## 门禁
- test:fleet / test:font-scale / build 的实际输出

## 与 SPEC 不一致之处
```
