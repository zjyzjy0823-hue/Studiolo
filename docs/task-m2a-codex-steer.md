# M2a 任务：Codex steer 端到端 + initialize 超时/版本门

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `5612406`，M1a/M1b 已提交。
> 目标：让 Codex 会话在运行中能“插话”而不是只能中断重发；同时把 app-server initialize 的卡死/旧版本风险收掉。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_codex_steer.py`（新建）
- `agent-node/tests/test_agent_node.py`（如需补 daemon 用例）
- `agent-node/tests/test_adapters_and_transfer.py`（如需补 Codex probe 断言）

## 明令禁止

- 不改前端、backend、OpenCode adapter。
- 不改 `base.py` 的抽象方法签名。
- 不 commit、不 push。
- 不新增依赖；不做无关重构。
- 不改现有断言来“让它过”；如现有断言依赖“Codex 不支持 steer”，按新行为更新并保留业务语义。

## 现状

- 前端/outbox 已经有完整 steer 流程：`prompt.steer` → `SteerAccepted` / `SteerRejected`；后端 `steer` capability 来自 adapter `probe()` 的 capabilities。
- daemon `prompt.steer` 目前硬限制 `provider != "hermes"` 直接拒绝；`prompt.send` 运行中降级插话也会尝试 `adapter.steer`。
- `CodexAdapter` 没有 `steer` 方法；`probe()` capabilities 没有 `"steer"`。
- `StdioJsonRpcProcess.call` 支持 `timeout`；`_ensure_proc` 的 `initialize` 目前用默认 60s，且不识别 `Already initialized`。

## 实现要求

### A. CodexAdapter.steer

在 `CodexAdapter` 增加：

```python
async def steer(self, *, session_id: str, text: str) -> bool:
    turn = self._turns.get(session_id)
    if not turn or turn.done.done() or not turn.run_id:
        return False
    proc = await self._ensure_proc()
    await proc.call("turn/steer", {
        "threadId": session_id,
        "expectedTurnId": turn.run_id,
        "input": [{"type": "text", "text": text}],
    })
    return True
```

要求：

- 无 active turn / 无 run_id 时返回 `False`，不要抛异常。
- 上游 `turn/steer` 失败时让异常抛给 daemon，由 daemon 回 `SteerRejected`。
- `input` 必须是 `UserInput[]`（text 项）；不要传 `additionalContext`。
- 如果需要 `clientUserMessageId`，不要伪造；可不传。

### B. Codex probe capability

`probe()` 的 capabilities 增加 `"steer"`（保持原有顺序/内容，不删旧项）。
`AdapterProbe` 的 version gate：

- 新增纯函数 `_parse_codex_version(text) -> tuple[int,int,int] | None`，从 `codex-cli 0.171.0` 这类字符串解析。
- `MIN_CODEX_VERSION = (0, 149, 0)`。
- `probe()` 调用 `probe_cli_binary` 后，如果解析出版本且 `< MIN_CODEX_VERSION`，返回 `status="unavailable"`（version 保留），capabilities 照旧；无法解析则保持原行为。
- 不要因版本 gate 修改 `probe_cli_binary` 的全局行为（只限 CodexAdapter）。

### C. initialize 超时与幂等

`_ensure_proc`：

- `initialize` 调用加 `timeout=30.0`。
- 捕获 `TimeoutError` / `asyncio.TimeoutError`：
  - `await self._proc.stop()`；
  - `self._proc = None`；`self._initialized = False`；
  - 抛 `RuntimeError("Codex app-server initialize timed out")`，消息要能让 UI 显示。
- 捕获 `JsonRpcError`，如果 message 包含 `already initialized`（大小写不敏感），当作成功；其他继续抛。
- 成功后仍发 `notify("initialized")`。
- 不要吞掉 `_init_lock`；超时清理要在锁内完成。

### D. daemon 放开 Codex steer

`prompt.steer` 分支：

- 条件从 `provider != "hermes" or not text or steer_fn is None` 改为 `not text or steer_fn is None`。
- 保留：
  - 本地 active（`key in self._active_runs`）→ 调 `adapter.steer`。
  - 非本地 active：只有 `HermesWsAdapter` 允许 `steer_external`；其他 provider 继续回 `idle`。
- 不要影响 Hermes 外部 steer 的现有语义。
- `prompt.send` 运行中降级插话逻辑不需要改；Codex 加了 `steer` 后会自动生效。

### E. 测试

至少覆盖：

1. `test_codex_steer.py`：
   - 有 active turn + run_id：`steer()` 调 `turn/steer`，参数含 `threadId`、`expectedTurnId`、text input。
   - 无 active turn：返回 False，不调用上游。
   - active turn 已 done：返回 False。
2. `test_codex_steer.py`：
   - `probe()` capabilities 含 `"steer"`。
   - 版本 `0.148.0` → status `unavailable`；`0.171.0` → `ready`。
3. `test_codex_steer.py` 或 `test_adapters_and_transfer.py`：
   - `initialize` 超时：fake proc 的 `call` 挂起超过 30s（用 monkeypatch/缩短 timeout 或 fake `call` 抛 `TimeoutError`），断言 `_proc` 被 stop、异常消息正确；不要在测试里真等 30s。
   - `Already initialized` 当成功：fake `call` 抛 `JsonRpcError(-32600, "Already initialized")`，断言初始化继续、`notify("initialized")` 被调用。
4. daemon：
   - `prompt.steer` 对 Codex provider + local active + `adapter.steer` 返回 True → `SteerAccepted`。
   - Codex 非 local active → `SteerRejected` / `idle`（不调 `steer_external`）。
   - 现有 Hermes steer 用例保持通过。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_codex_steer.py tests/test_agent_node.py tests/test_adapters_and_transfer.py tests/test_hermes_ws.py -q
.venv/bin/python -m pytest tests/ -q
```

- 全量若只剩 `alembic` e2e 既有失败，标注即可。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
