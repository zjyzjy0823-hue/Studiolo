# 工作日志归组

归组是展示层投影，不改原始消息、同步、回执或真实执行回合。独立操作卡要保留可操作性。

- 当前接口以 [渲染实现](../src/services/messageSegments.ts) 为准。
- 相邻的旧式工具消息、显式归属的跨轮续跑、不同节点和提供方、保留原卡和操作卡的契约，由 [归组回归测试](../tests/worklog-grouping.test.mjs) 执行。
- 真实回合与用户任务为何不是同一概念，见[历史根因记录](chat-turn-episode-rootcause.md)。
