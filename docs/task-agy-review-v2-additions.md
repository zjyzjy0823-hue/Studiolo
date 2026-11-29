# 任务：评审 riri 对 v2 方案的 3 处补充（要不要加）

> 你上一轮已经完成 `docs/review-agy-event-bus-2026-11-29.md`，并给出 v2 架构。
> 这一轮只做一件事：**判断 riri 提出的 3 处补充 + 1 条风险是否应该加进 v2**，逐条给「采纳 / 不采纳 / 改造后采纳」，并给实现要点。
> 只读任务，不要改文件、不要 commit，结论打印到 stdout。

## 0. 先读这些

| 内容 | 路径 |
|---|---|
| 你的上一轮复核 | `/Users/zjy/Projects/Nexa-LumaDock/docs/review-agy-event-bus-2026-11-29.md` |
| 修正版设计（v2） | `/Users/zjy/Projects/Nexa-LumaDock/docs/design-session-event-bus-v2.md` |
| Studiolo 实现 | `/Users/zjy/Projects/Nexa-LumaDock/agent-node`（`session_events.py`、`daemon.py`、`adapters/`）、`src/stores/fleet.ts` |
| Hermes | `/Users/zjy/.hermes/hermes-agent` |
| T3 Code | `/Users/zjy/.hermes/cache/scratch/refs/t3code`（blobless clone，缺文件用 `git -C <dir> show HEAD:<path>`） |
| Orca | `/Users/zjy/.hermes/cache/scratch/refs/orca` |

## 1. 待评审的 4 条

### R1. 展示收尾 与 订阅收尾 分离（two-phase completion）

riri 的主张：按 v2，agy 的 continuation 用 20s/120s 静默窗收尾；如果前端在整个窗口都显示"正在输入"，用户会以为卡住。应改成：
- 收到 `usage_update` / `message.complete` / `session.idle` 等**终态信号**就**视觉结算**（停光标、解锁输入框、可发下一条）；
- 但适配器**继续订阅**，后到的帧原地追加到同一条消息/同一个 run。

请判断：这是否就是 T3 的 `deferFinalizeForBackgroundWork` + `turn.terminal` 两阶段？Orca 是否有等价物（`agentTurnEnded` / `AcpTurnMessages.owner()`）？在 Studiolo 现有前端（`src/stores/fleet.ts` 的 streaming/run 状态机）里，这样拆会不会引入"消息已结算又追加"的渲染问题？

### R2. continuation 需要来源标记

riri 的主张：`session_events.record` 现在把 `TextDelta{idle:true}` 记成 `notice`（`agent-node/agent_node/session_events.py:663`）。改成 continuation run 后，`turn.started` 必须带 `source: prompt | continuation | background`，否则重连/快照会把后台回合渲染成用户发起的回合。

请判断：
- T3（`message.dispatch` 的 `createdBy`/`source`）、Orca（`agent:<uuid>` 回合）各自怎么表达"这不是用户发起的"？
- Studiolo 的 `session.snapshot` / `session.older` 投影（`session_events.py` + `daemon.py`）需要哪些字段才能不改前端就区分？
- 是否应该顺手把现有的 `idle → notice` 映射改掉？会不会破坏已发布的兼容性（v0.9.15 客户端）？

### R3. Codex 自动唤醒策略

riri 的主张：`message_text` 会真的让 Codex 花一次推理。默认应该**只更新工具卡（零成本）**；只有用户显式要求总结、或 `/goal` 类模式才主动 `turn/start`。

请判断：
- T3 在什么条件下才走 `message_text`（找出真实触发条件与默认值，别只看类型定义）；
- Orca 对 Codex 后台完成是怎么处理的（有没有等价开关）；
- 对 Studiolo 这种"手机端看结果"的产品，默认关会不会导致用户看不到后台任务产出？（给出你建议的默认值和用户可见的提示方式）

### R4. 推送与历史刷新的去重

riri 的风险：同一条后台消息可能既来自推送、又来自一次 `session.snapshot` / 历史刷新，重连后出现两条。

请判断：
- Studiolo 现有 `session.snapshot` 合并逻辑（`agent-node/agent_node/session_events.py` 的投影、`daemon.py` 的 snapshot 路径）**是否已经按 messageId 去重**？给出实际代码证据；
- T3/Orca 用什么键做幂等（`sequence` / `messageId` / `item id`）；
- 如果 Studiolo 没有，应该在投影层还是前端去重（给理由）。

## 2. 另外两个问题（必须回答）

1. **v2 还缺什么？** 除了 R1–R4，你认为 v2 还有哪一处会在真实使用中出问题（按严重度给 ≤3 条，每条带 `文件:行号`）。
2. **P0 是否安全**：`agent_node/adapters/hermes_ws.py:589` 的 `lazy=True` 如果直接去掉，会不会带来副作用（例如冷恢复时多起一个通知线程、或与 `session.events.since` 的重放冲突）？给出你的判断与验证方法。

## 3. 输出格式

```
## 一、R1–R4 裁决
| 编号 | 裁决 | 依据（文件:行号） | 实现要点 |
（采纳 / 不采纳 / 改造后采纳；每条实现要点 ≤5 行）

## 二、v2 还缺什么（≤3 条，按严重度）

## 三、P0（去 lazy=True）是否安全 + 验证方法

## 四、最终结论：v2 定稿应该长什么样（≤30 行，只写改动点）
```

## 4. 禁止

- 不改文件、不 commit
- 没有 `文件:行号` 的判断不要写
- 不要重复上一轮已经确认的事实，只写新增结论
