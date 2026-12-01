# SPEC · 空间视图接真数据（S1 + S2）

> 分支 `feat/universe-orchestration-ui` 已合进 main（`077a198`），页面能跑，但**显示的是假节点**：
> 顶部标签是 `MacBook / Ubuntu / Win11`，三台不存在的机器。

---

## 1. 根因（已定位，别再查）

| 位置 | 现状 |
|---|---|
| `src/pages/UniversePage.vue:117` | `isLiveMultiNode = fleet.nodes.length >= 2` —— 只有 ≥2 台机器才用真数据 |
| `src/pages/UniversePage.vue:156-176` | `loadUniverseData()`：live 就调 `buildLiveFleetUniverse(...)`，否则 `createDemoUniverse()` |
| `src/pages/UniversePage.vue:185-190` | watch 只在 `isLiveMultiNode` 为真时才重建 |
| `src/components/universe/universeModel.ts:325-343` | 三个写死的演示星：`star-mac`(MacBook) / `star-gpu`(Ubuntu) / `star-win`(Win11) |

用户只有 **1 台节点（Mac mini）**，所以永远走 demo 分支。

## 2. S1：删掉演示数据，一台机器也走真数据

1. **删掉演示分支**：`createDemoUniverse()` 与其依赖的写死星体（`universeModel.ts:325-343`）整体移除。
   演示对话（`universeModel.ts:445` 那条「Win11-Lab 当前离线」）也一并删。
2. **阈值改成 1**：`isLiveMultiNode` → 改名 `hasNodes`，条件 `fleet.nodes.length >= 1`。
3. **0 台机器时不要造假**：显示一个空状态覆盖层 —— 一句「还没有接入任何节点」+ 指向「设备」页的提示。
   **不要**回退到演示数据。
4. **watch 一直生效**：节点数、会话数、待批数任一变化就重建（去掉 `if (isLiveMultiNode)` 这个门）。

## 3. S2：单节点也要渲染正确

`buildLiveFleetUniverse(nodes, sessionsByKey, messagesBySession, runningBySession, pendingApprovals)` 是现成的，
重点是**一台机器时**的表现：

- 1 个节点 → 1 颗星，居中；该节点的会话变成行星环绕
- 会话标题过长要截断，不能撑破星体
- 运行中的会话要有视觉区分（现有 `runningBySession` 已传入，确认真的用上了）
- 待批（`pendingApprovals`）要能落到对应的行星上，点开能看到

**编排会话不会出现**：节点侧的 `sessions.list` 已过滤 `[orch:`，这里不用额外处理（但别自己再拉一份全量列表绕过它）。

## 4. 禁止

- ❌ 不改 `backend/**`、`agent-node/**`
- ❌ 不做 S3（把 Run/Task 投射成星体）——那是下一轮
- ❌ 不动 `resolveGate` 的假动作（S4 再修），但也不要新增假动作
- ❌ 不引入新依赖
- ❌ 不改 `universeCanvasRenderer.ts` 的渲染算法（除非为了删 demo 必须动）
- ❌ 不 commit

## 5. 门禁

```bash
npm run test:fleet        # 95/95 必须仍绿
npm run test:font-scale   # 裸 px 必须 0
npm run build             # 必须成功
```

## 6. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 删掉了什么
- 演示星体 / demo 函数 / 阈值 各一行，带 文件:行号

## 空状态
- 0 节点时显示什么（文件:行号）

## 门禁
- test:fleet / test:font-scale / build 的实际输出

## 与 SPEC 不一致之处
```
