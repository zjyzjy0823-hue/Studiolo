# 任务 S4 · continuation 来源标记 + 前端不再把迟到帧翻回 streaming

## 前置（已提交，别重做）

- S1 `fd92ef0`：事件日志默认启用、快照跨重启可读
- S2 `ead472a`：先落盘再推送、外部回合补 `turn.started`、旧 epoch 翻页
- S3：`lazy` 按调用意图分流（以最新 HEAD 为准）

## 目标 1：`turn.started` 带来源

1. `session_events.py:675` 的 `turn.started` payload 增加 `source`：
   - 取 `frame.get("source")`，缺省 `"prompt"`；
   - 允许值 `"prompt" | "continuation" | "background"`，其他值一律当 `"prompt"`（不要让脏值进库）。
2. `fold_ordered`（`session_events.py:292-299`）把 `source` 透出到 `snapshot.turns[i].source`（缺失时 `"prompt"`）。
3. `daemon.py` 里 S2 新增的外部回合 `Accepted`（`_next_external_run_id`）显式带 `"source": "continuation"`。
4. 行为不变：continuation 仍**不**写 `message.user`。

## 目标 2：前端迟到帧不再把已结算回合翻回 streaming

现状（已核实）：`src/stores/fleet.ts`
- `ThoughtDelta`（`:2776`）、`TextDelta`（`:2798`）、`ToolCallUpdate`（`:2824`）都无条件 `streaming: true`；
- `Completed` 会删 `runningBySession`（`:3274` 附近）并把 running 工具强制标 completed（`:670-696`、`:3232`）。

要求：
1. **非活跃回合的帧不得把消息翻回 streaming**：处理 delta/tool 更新时，如果 `frame.runId` 不等于该会话当前活跃 run（会话已结算），只更新内容，不设 `streaming: true`、不重建 `runningBySession`。
2. **后台工具保留 running 状态**：`settleSessionRunningTools` 跳过带 `backgrounded: true`（若当前没有该字段，就用 `frame.toolOutlivesPrompt` / 工具自身 `status === 'running' && backgrounded`）的工具；其余行为不变。
3. 不改消息分组、不改气泡样式、不加新 UI 控件。

## 测试

1. 后端：`turn.started` 的 source 三种取值落库 + `fold_ordered` 透出；脏值回落 `"prompt"`。
2. 前端（`tests/fleet.test.mjs`，`npm run test:fleet`）：
   - 已结算会话收到 `TextDelta`/`ToolCallUpdate` → 消息 `streaming` 保持 false，但正文/工具结果被追加；
   - `Completed` 结算时，`backgrounded: true` 的工具仍是 running。
3. 既有用例不得弱化。

## 禁止

1. 不改适配器、不改 `Codex` 路由（下一阶段）
2. 不删除 `idle: true` 分支（轮询删除单独做）
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit
```
基线：agent-node `1 failed, 547 passed`；`test:fleet` 74 passed；`vue-tsc` 通过。

## 交付格式

同以往，另加「前端改了哪几处判定，为什么不会影响正在流式的回合」。
