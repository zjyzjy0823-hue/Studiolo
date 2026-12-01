# SPEC · 修「会话/节点消失后审批卡还挂着」

> 类型：bugfix（不是功能）。只修数据链路，不加任何 UI、不加状态标签、不重构。
> 交付：不 commit。改完自己跑 `npm run test:fleet`，按第 5 节报告。

---

## 1. 要恢复的唯一不变量

**会话或节点消失时，它名下的审批卡与表单必须同时消失。**
不允许出现"点不动、点了一点反应也没有"的幽灵审批卡片。

## 2. 现状（两处同源缺口）

### 缺口 A：删会话时漏摘审批卡

`src/stores/fleet.ts` 的 `SessionDeleted` 分支（约 3093 行）已经清了十几样东西，也调了 `dismissSessionForms(sKey, new Set())`，**但没有调 `dismissSessionApprovals(sKey)`**。

后果：删掉一个有待批项的会话后，`pendingApprovalsList` 里仍留着它的卡，聊天页与「空间」页都会显示一张永远无法解决的 Gate。

### 缺口 B：删节点时没管它名下的会话

`removeNode(nodeId)`（约 1218 行）只做了 `nodes.value = nodes.value.filter(...)`，该节点名下会话的审批卡与表单仍在。

## 3. 改法（只动这两个函数体）

### A. `SessionDeleted` 分支

在 `dismissSessionForms(sKey, new Set())` 之后紧接一行：

```ts
dismissSessionApprovals(sKey)
```

### B. `removeNode`

在 `nodes.value = nodes.value.filter(n => n.id !== nodeId)` 之后，追加：

```ts
// 该节点名下的会话已不可达：摘掉它们的待批卡与表单，避免幽灵审批。
for (const [key, sess] of Object.entries(sessionsByKey.value)) {
  if (sess.nodeId !== nodeId) continue
  dismissSessionApprovals(key)
  dismissSessionForms(key, new Set())
}
```

**明确不要做**：不要顺手删除 `sessionsByKey` 里的会话（那会改变"删节点后还能看到历史会话列表"的现有行为，属于产品决定，不在本次范围）。

## 4. 测试

`tests/fleet.test.mjs` 里已有父套件中包含一条用例「失败响应、节点掉线、删除和主动断开均释放 pending 及 timer」，里面已经调用了 `f.receive({ type: 'SessionDeleted' })`。

**做法**：在该父套件的**末尾追加一个新的 `await t.test(...)`**，不要修改任何已有用例。

新用例要求：

1. 用 `fixture(t)` 造出会话；
2. 先注入一张待批卡（参考同文件 388–423 行已有的写法：通过 `session.snapshot` 响应带 `pendingApprovals`，再断言 `fleet.pendingApprovalsList` 非空）；
3. 调 `f.receive({ type: 'SessionDeleted' })`；
4. 断言 `f.fleet.pendingApprovalsList` 变为 `[]`，且 `f.fleet.sessionsByKey[f.key]` 已不存在；
5. `f.clean()` 收尾。

如果造卡的方式在现有 fixture 下不可行，**不要改 fixture**，改用直接调用 store 的 `respondPermission` 之外的可达路径；实在做不到就在报告里说明并只保留断言代码注释，不要为了过测试放宽断言。

## 5. 验收与报告

```bash
npm run test:fleet      # 必须全绿，且新增用例确实被执行（不是 skip）
npm run build           # 类型检查必须过
```

报告格式：

```
## 改动文件
- <path> (+N/-M)

## 两处改动位置
- A: 文件:行号
- B: 文件:行号

## 测试
- npm run test:fleet：N pass / N fail（新增用例名：…）
- npm run build：exit N

## 与 SPEC 不一致之处
- （无则写"无"）
```

## 6. 明令禁止

- ❌ 不 commit / push / 建分支。
- ❌ 不改 `SessionDeleted` 与 `removeNode` 之外的任何逻辑；这两个函数体之外一行都不许动。
- ❌ 不改 `src/stores/fleet.ts` 里已有的未提交改动（该文件工作区有用户自己的 WIP，改动区域不重叠，不要格式化、不要重排）。
- ❌ 不改 UI 组件、不改文案、不加"已失效"之类的状态标签。
- ❌ 不放宽或删除已有断言来求绿；不改 fixture 的既有行为。
- ❌ 不改 `tests/fleet.test.mjs` 里已有的任何用例。

额度耗尽时：保留改动，不要 revert，在报告里写清完成到哪一步。
