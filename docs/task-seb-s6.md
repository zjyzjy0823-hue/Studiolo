# 任务 S6 · 删除空闲轮询与 `idle` 分支

## 前置（已提交，别重做）

S1 `fd92ef0`、S2 `ead472a`、S3 `e5bb497`、S4 `1337e73`、S5 `42e8d57`。
回合外消息现在走原生推送 + 落盘，轮询已无存在必要。

## 目标：把轮询彻底删掉（不留兼容分支）

### 1. `agent-node/agent_node/daemon.py`

删除：
- `IDLE_TRANSCRIPT_INTERVAL_SECONDS`（`:88`）
- `class IdleTranscript`（`:112`）
- `self._idle_transcripts`（`:350` 及全部引用：`:492`、`:1461-1462`、`:1546-1547`、`:1968-1969`、`:2149-2152`）
- `watch_idle`（`:1048` 及 `:1461`、`:1546`、`:1968`、`:2149` 的判断）
- `_poll_idle_transcripts`（`:2295`）、`_idle_transcript_watcher`（`:2320`）、其 task 创建与取消（`:2356` 与关闭路径）

注意：
- `:492` 那段是给轮询用的 `last_event_at` 刷新，整块删；`_on_external_session_event` 的其余逻辑（落盘 + 推送）必须保持。
- 删除后 `handle_command` 里不再需要 `fetch_transcript` 的 `hasattr` 判断。

### 2. 适配器

删除 `agent-node/agent_node/adapters/hermes_ws.py` 的 `fetch_transcript`（`:1021` 起）。
若其他适配器也有同名方法（当前无），一并删除。

### 3. `session_events.py`

`:663` 的 `kind == "Notice" or (kind == "TextDelta" and frame.get("idle"))` 改为只保留 `kind == "Notice"`。
（`idle` 帧不再产生，这条映射失去意义。）

### 4. 前端 `src/stores/fleet.ts`

删除 `:2788` 起的 `if (frame.idle && frame.messageId) { ... }` 整块（含 `cachedHistoryKeys.delete` / `appendMessage` 分支），TextDelta 走统一路径。

### 5. 测试

- 删除 `agent-node/tests/test_hermes_ws.py` 里两个 idle 轮询用例（`:512`、`:559`）。
- 新增一条断言：`AgentNodeDaemon` 实例不再有 `_idle_transcripts` / `_poll_idle_transcripts` 属性；`HermesWsAdapter` 不再有 `fetch_transcript`。
- 检查 `tests/fleet.test.mjs` 是否引用 `idle`，有则删除对应用例。
- 其余用例不得弱化。

## 禁止

1. 不改 S1–S5 已落地的逻辑（落盘、epoch、lazy、来源标记、settled runs）
2. 不改 Core/backend、不加新功能
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
```
基线：agent-node `1 failed, 577 passed`；`test:fleet` 77；`vue-tsc` / `build` 通过。删除用例后通过数会减少，**失败集合必须仍只有那一个 `alembic` 用例**。

## 交付格式

同以往，另附「删除清单」（文件:行）与「删除后通过数变化」。
