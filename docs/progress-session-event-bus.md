# 进度 · 会话级事件总线（回合外推送）

> 分支：`feat/session-event-bus`（从 `main @ 3787546` 切出，共 9 个提交）
> 设计：`docs/design-session-event-bus-v2.md`｜复核：`docs/review-agy-event-bus-2026-11-29.md`、`docs/review-agy-v2-additions-2026-11-29.md`
> 原则：先落盘再推送、单一归属入口、不做轮询兜底

## 阶段表

| 阶段 | 提交 | 内容 | 门禁 |
|---|---|---|---|
| S1 | `fd92ef0` | 事件日志默认启用；`session.snapshot` 按 `recorded_epoch` 读，重启不丢历史 | 541 passed |
| S2 | `ead472a` | 先落盘再推 Core（断线不丢）；外部回合补 `turn.started`；旧 epoch 翻页 | 547 passed |
| S3 | `e5bb497` | `lazy` 按调用意图分流（打开/发送=False，读/改名/删除=True），缓存 key 带 lazy | 564 passed；真机线程 +1 验证 |
| S4 | `1337e73` | `turn.started.source`；前端迟到帧不再翻回 streaming；后台工具不被强结算 | 571 passed；fleet 77 |
| S5 | `42e8d57` | Codex 晚到通知路由到已结算回合（50 条 / 30 分钟 TTL） | 577 passed |
| S6 | `25a7231` | **删除** 2s 轮询、`fetch_transcript`、`idle` 分支（净 -150 行） | 576 passed；fleet 77 |
| S7a | `fa5eb55` | Hermes 后台进程输出 → `proc-*` terminal 工具卡（去重 + 落盘） | 580 passed |
| S7b | `5165064` | 设置开关「后台任务完成后自动总结」（默认关，localStorage） | fleet 83；build 通过 |

## 真机证据

| 验证 | 结果 |
|---|---|
| `lazy=False` 是否真起通知线程 | `hermes serve` 线程 57 → 58（lazy）→ **59（非 lazy）** |
| 回合外是否有帧 | 回合 16.5s 结束后，35.1s 收到 `agent.terminal.output`（进程 20s 后退出） |
| 轮询是否已删 | `grep fetch_transcript/_poll_idle/watch_idle` 在源码中为 0 命中 |

## 已知缺口（第 2 期）

1. **agy / OpenCode 仍是"回合外丢弃"**：`_on_acp_update` 在无 turn 时 return；OpenCode 的 SSE 仍在 `send_prompt` 内打开。Hermes 与 Codex 已能推送。
2. **Hermes 是否"新起一个回合总结"由 Hermes 自己决定**：当前 `concise` 模式只发 `agent.terminal.output` 状态，不会自动让 agent 再写一段；要它主动总结需改 Hermes 的 `display.background_process_notifications` 或由客户端发 `message_text`。
3. **自动总结开关是本地偏好**（不同步 Core），换设备需重设。
4. `session.older` 旧 epoch 已修，但 Core HTTP 快照接口仍只接受 `sessionId/provider`，未透传 epoch。
