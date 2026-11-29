# 任务 S3 · Hermes `lazy` 按调用意图分流

## 背景（已核实）

- `hermes_ws.py:584-606` `_do_resume()` 对所有非 canonical 会话一律加 `params["lazy"] = True`。
- `lazy=True` 告诉 Hermes「这个会话不用建通知线程」，代价是**后台任务完成的消息永远不推**。
- 但 `lazy` 也有正当用途：翻历史、改名、删会话、探活、旁观子代理时，如果强制非 lazy，Hermes 会为此建完整 `AIAgent` + `tui-notif-poller-{sid}` 线程；Studiolo 的 WS 长连接不释放 → 线程与内存线性增长，还可能触发 `_maybe_schedule_auto_continue` 误跑。
- 因此**不能一刀切**，必须按调用点分流。

## 目标

1. `_resume()` / `_do_resume()` / `_session()` 增加 `lazy: bool = True` 参数并透传。
2. **`_resume_cache` / `_resume_inflight` 的 key 必须包含 `lazy`**（否则先 lazy 后非 lazy 会命中旧缓存，等于没改）。
3. 调用点分流：

| 调用点 | lazy |
|---|---|
| `open_session()` 已有会话分支（`:985`） | **False** |
| `send_prompt()` 路径上的 `_session()`（`:1241` 附近及发送前解析） | **False** |
| `get_history()`（`:1016`） | True |
| `get_history` 分页/`session.older`（`:1028`） | True |
| `read_session_replay()`（`:656`） | True |
| `processes` / `subagents` 列表（`:985` 前的 `_session_list`、`:623`） | True |
| `get_context_usage()`（`:1160`） | True |
| `rename_session()`（`:1173`） | True |
| `delete_session()`（`:1186`） | True |
| `_probe_session_running()`（`:424-427`，本来就没传 lazy） | 保持不变（True 语义） |
| 子代理旁观路径（若存在独立 `_session` 调用） | True |

如果某个调用点判断不了，**保留 True（保守）并写进交付报告的「不确定项」**，不要猜成 False。

4. canonical 模式本来就不传 `lazy`，保持不变。

## 测试

1. 更新 `tests/test_hermes_ws.py:110-125` 的断言：不再固定「非 canonical 必带 lazy=True」，改为覆盖两个方向：
   - `open_session` / `send_prompt`（非 canonical）→ `session.resume` 的 params **不含** `lazy` 或 `lazy=False`（按你的实现二选一，测试要写成断言"不是 True"）
   - `get_history` / `rename_session` / `delete_session` → `lazy=True`
2. 新增缓存 key 测试：先 `lazy=True` 调一次，再用 `lazy=False` 调同一会话 → **必须真的发出第二次 `session.resume`**（证明没命中旧缓存）。
3. 回归：canonical 模式下所有调用都不带 `lazy`。

## 禁止

1. 不改 daemon、不改前端、不改其他适配器
2. 不动 `session.events.since` 重放逻辑与 `_deliver` 的 seq 去重
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
```
基线：`1 failed, 541 passed`（S2 之后以最新数字为准）。失败集合必须不变。

## 交付格式

同以往，另加一节「哪些调用点你判断为 True / False，以及为什么」。
