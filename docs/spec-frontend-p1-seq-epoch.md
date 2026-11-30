# SPEC · P1 前端：会话序号改动的前端清单（可选清理，非阻塞）

> 面向：JY 晚上自己动手
> 结论先说：**这一阶段前端没有"必须改"的项。** 后端上线后现有前端逻辑会自动变正确，下面 6 项是清理与防御，按收益排序，可分批做。

---

## 0. 为什么"不用改也能对"

后端的改动是**只改取值语义、不改字段名**：

| 字段 | 改前 | 改后 |
|---|---|---|
| `streamId` | 内存里这一代流的 uuid，**节点重启就变** | 事件日志代际（持久），**重启不变** |
| `seq` / `sequence` | 每个 `SessionStream` 从 0 数 | 从该会话已落盘的最大值继续 |
| `epoch` | 无 | 新增，值等于 `streamId` |

前端现在的判断逻辑是「`streamId` 变了 → 丢弃缓冲 → 请求 snapshot」。改造后 `streamId` 不再随重启变化，于是：

- 节点重启后，客户端**不会**再误判成"换了一代"，游标可以继续用；
- `seq` 连续，`flushStreamBuffer` 里 `frame.sequence === cursor + 1` 的判断自然成立；
- 断线重连只补差量，不再每次全量拉一遍。

**换句话说：这次是后端把"代际"这个概念做实，前端白拿收益。**

---

## 1. 必改清单：0 项

无。

唯一的前置条件：后端 `docs/spec-backend-p1-seq-epoch.md` 已落地并部署到节点，且线上帧已带 `epoch`。**在后端没上线前，前端不要动第 2 节里的任何一项**（尤其第 4 项）。

---

## 2. 可选清单（后端上线后再做）

### 2.1 流控比较统一用 `seq`（低风险，5 分钟）

`src/stores/fleet.ts`

```ts
// :1938 applyStreamFrame
const sequence = frame.sequence ?? frame.seq          // 现在
// 改成
const sequence = frame.seq ?? frame.sequence          // 之后
```

同理 `:1410 commitCursor`、`:1959 applyStreamReplay`、`:2006/:2018` 各处。

**收益**：`sequence` 是兼容字段，将来可能要删；先让读取路径以 `seq` 为主。
**风险**：无（两者恒等）。

### 2.2 `bufferStreamFrame` 去重键换成 `(epoch, seq)`（低风险，5 分钟）

```ts
// :1914 现在
if (!state.buffer.some(row => row.streamId === frame.streamId && row.sequence === frame.sequence))
// 改成
if (!state.buffer.some(row => row.epoch === frame.epoch && row.seq === frame.seq))
```

**收益**：语义明确，为将来删 `streamId` 铺路。
**风险**：需要 `FleetWsEvent` 类型先加 `epoch?` / `seq?`（见 2.5）。

### 2.3 `flushStreamBuffer` 的"换代"判据换成 `epoch`（低风险，10 分钟）

```ts
// :1941
const streamId = streamIdBySession.get(sKey)     // 现在
...
if (frame.streamId !== streamId) break
// 改成
const epoch = epochBySession.get(sKey)
...
if (frame.epoch !== epoch) break
```

配套：把 `streamIdBySession`（:526）整体重命名为 `epochBySession`，写入点 `:1969`、`:2048`，清理点 `:875`、`:3130`、`:3866` 一起改。

**收益**：名字与实际含义一致，后人不会误以为它是"每次重启换一个"。
**风险**：纯重命名，但**动了 6 处**，务必 `npm run test:fleet` + `npm run build`。

### 2.4 删掉 `Accepted / Steer*` 旁路（**收益最大，但有前置条件**）

```ts
// :2040-2042 现在
if (frame.type === 'Accepted' || frame.type === 'SteerAccepted' || frame.type === 'SteerRejected') {
  applyWsEvent(frame)
}
// 以及 :2055-2059 的 else 分支（提交游标）
```

**这两段是 2026-11-26「发送中卡死」事故的热修补丁。**

删掉的条件（**必须全部满足**）：
1. 后端已把控制帧（`Accepted` / `SteerAccepted` / `SteerRejected` / `Failed` / `DuplicateIgnored`）**移出带 `seq` 的流**，即这些帧不再有 `seq`/`streamId`；
2. 所有在线节点都已升级（旧节点还会给控制帧打 seq）；
3. `npm run test:fleet` 里有覆盖"重连 gap 期间收到 `Accepted`"的用例。

**收益**：控制面彻底脱离数据面流控，这类事故绝迹。
**风险**：只做一半（前端删了、后端还没移）会**直接回归旧 bug**。所以这条建议等后端把"控制帧不进 seq 流"也做掉——那属于本 SPEC 之外的后端轮次，**今天别删**。

### 2.5 类型补齐（低风险，5 分钟）

`FleetWsEvent`（在 `src/stores/fleet.ts` 或 types 文件）：

```ts
epoch?: string        // 新增
seq?: number          // 新增
sequence?: number     // 保留，标 @deprecated 注释
streamId?: string     // 保留，标 @deprecated 注释
```

**收益**：后面 2.1–2.3 都要用它。

### 2.6 记录一次"重启不换代"的观测（0 代码，验收用）

节点重启后，在浏览器 devtools 里看同一条会话的帧：

- `streamId` 与重启前**相同** → 后端 OK；
- `seq` 接着涨（不回 0）→ 后端 OK；
- 前端没触发 `SessionStreamReplay` 全量 → 收益到手。

这条是**验收动作**，不是代码。建议先做它，确认后端真的生效，再动 2.1–2.3。

---

## 3. 明确不要动

- `outbox` / `flushOutbox` / `sendPromptToSession` 的排队重发逻辑（这一阶段协议没变）。
- `sessionSync.ts` 的 `readSyncMode()` 默认值 —— 切 `epoch` 模式是**阶段 2**，不是这一阶段。
- `src/components/chat/*` 的渲染逻辑。
- 你自己未提交的那 26 个文件里的任何内容（尤其 `src/services/fleet.ts`、`AgentChatThread.vue`、`InlineAttachmentCard.vue`）——先提交或收进分支再动上面这些。

---

## 4. 建议的动手顺序（约 40 分钟）

| 顺序 | 做什么 | 时间 | 依赖 |
|---|---|---|---|
| 1 | 2.6 观测验收：确认后端已生效 | 5 min | 后端已部署 |
| 2 | 2.5 类型补齐 | 5 min | — |
| 3 | 2.1 比较统一用 `seq` | 5 min | 2 |
| 4 | 2.2 去重键 + 2.3 重命名 | 15 min | 2 |
| 5 | 跑 `npm run test:fleet` + `npm run build` | 10 min | — |
| — | 2.4 删旁路 | **今天不做** | 等后端"控制帧出流" |

---

## 5. 验收

```bash
npm run test:fleet          # 必须全绿
npm run build               # 类型 + 生产构建
```

外加 2.6 的真机观测结论（贴一条帧的 `streamId` / `seq` 前后对比）。

---

## 6. 与后端的分工边界

| 谁 | 负责 |
|---|---|
| 后端（Codex，见 `spec-backend-p1-seq-epoch.md`） | epoch 持久化、seq 连续、占坑顺序与释放 |
| 前端（本文档） | 字段读取以 `seq`/`epoch` 为主、命名对齐、类型补齐 |
| 下一轮后端 | 控制帧移出 seq 流（之后才能做本文 2.4） |
