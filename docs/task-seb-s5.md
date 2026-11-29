# 任务 S5 · Codex 晚到通知路由到已结算回合

## 背景（已核实）

- `codex.py:878-890` `_dispatch_notification()`：`event_turn_id != run_id_active` 时**直接 return**。
- 后果：上一回合的后台命令/子代理在下一回合开始后才产出 `item/commandExecution/outputDelta`、`item/completed`，这些帧被当成"别的回合"丢掉，工具卡永远停在 running。
- T3 Code 的做法：`settledTurns` + `inheritedBackgroundTurnItems`，把晚到条目**原地更新到旧 run**（不新开气泡）。
- 前端 S4 已保证：非活跃 run 的帧只追加内容、不把消息翻回 streaming，所以晚到帧打到旧 run 上是安全的。

## 目标

1. `codex.py` 维护「已结算回合 → 发射器」表：
   - key：`turnId`（本条 thread 内唯一即可）；
   - value：`(run_id, request_id, emit, completed_at, last_frame_at)`；
   - 上限 50 条，TTL 30 分钟（`last_frame_at` 刷新），超限按最久未活动淘汰。
2. 回合正常结束时（`turn/completed` 或 `Failed`）把该回合的 emit 存入该表；`cancel/close` 时清理。
3. `_dispatch_notification()` 的过滤改为三段：
   - `turnId == 当前 active run` → 原逻辑；
   - `turnId` 命中 **settled** 表 → 用表中的 `run_id/request_id/emit` 发帧（工具更新、文本追加都走这条），并刷新 `last_frame_at`；
   - 都不命中 → 丢弃（保持现状）。
4. 晚到帧的 `runId` 必须是**旧 run 的 id**（不是当前回合的），这样前端会更新旧气泡。
5. 不做 `thread/backgroundTerminals/list` 对账（下一阶段，若需要）。

## 必读

- `agent-node/agent_node/adapters/codex.py`：`_dispatch_notification`（`:878+`）、`_on_notification`（`:832+`）、回合终态处理（`turn/completed`）
- `agent-node/agent_node/adapters/base.py` 的 emit 契约
- `agent-node/tests/test_codex_events.py` 的现有构造方式

## 测试

1. 已完成回合收到晚到 `item/completed` → **不丢**，且 `runId` 等于旧 run、emit 收到该帧。
2. 未完成的回合 + 未知 turnId → 仍丢弃。
3. 超过 TTL（用 monkeypatch 时间）后晚到帧 → 丢弃，表不泄漏。
4. 正常回合内通知行为不变（现有用例不得弱化）。

## 禁止

1. 不改 Hermes / agy / OpenCode 适配器
2. 不删轮询、不改前端（下一阶段）
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
```
基线：`1 failed, 571 passed`。失败集合必须不变。

## 交付格式

同以往。
