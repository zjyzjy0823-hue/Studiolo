# M3b 任务：Codex / OpenCode 原生 fork 接口

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `76907b5`。
> 目标：把两家真实存在的 fork 能力接成 adapter + daemon 接口；本阶段不改前端，现有“上下文种子 fork”继续可用，下一阶段再切 UI。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_native_fork.py`（新建）
- `agent-node/tests/test_agent_node.py`（如需补 daemon 用例）

## 明令禁止

- 不改前端、backend。
- 不做 revert（本阶段只做 fork；revert 语义复杂，留到后续）。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## 现状

- `CodexAdapter` 没有 `fork_session`；Codex app-server 有 `thread/fork`，支持 `threadId`、`lastTurnId`（fork 到某个 turn 为止）、`excludeTurns`、`name`。
- `OpenCodeAdapter` 没有 `fork_session`；OpenCode 1.x 有 `POST /session/{id}/fork`，body 可选 `{messageID}`，返回 `Session`；2.x 没有直接 fork 端点。
- daemon 没有 `session.fork` 命令。
- 前端已有“上下文种子 fork”（`forkSessionFromMessage`），本阶段不动它。

## 实现要求

### A. CodexAdapter.fork_session

```python
async def fork_session(
    self, *, session_id: str, last_turn_id: str | None = None, name: str | None = None,
) -> dict[str, Any] | None:
```

行为：

1. `proc = await self._ensure_proc()`；
2. params：
   ```python
   {"threadId": session_id, "excludeTurns": True}
   # last_turn_id 非空时加 "lastTurnId"
   # name 非空时加 "name"
   ```
3. `await proc.call("thread/fork", params, timeout=30)`；
4. 从结果里提取新 thread id，兼容：
   - `result["thread"]["id"]`
   - `result["threadId"]`
   - `result["id"]`
5. 提取不到 → 返回 `None`；
6. 返回：
   ```python
   {"sessionId": new_id, "provider": "codex", "sourceSessionId": session_id,
    "title": name or (result.get("thread") or {}).get("name") or new_id,
    "cwd": (result.get("thread") or {}).get("cwd")}
   ```
7. `JsonRpcError(-32601)` / 超时 → 返回 `None`；其他异常向上抛（让 daemon 报错）。

### B. OpenCodeAdapter.fork_session

```python
async def fork_session(
    self, *, session_id: str, message_id: str | None = None, name: str | None = None,
) -> dict[str, Any] | None:
```

行为：

1. `async with self._client()`；`prefix = await self._detect_api_prefix(c)`。
2. 只支持 1.x：`prefix == "/api"` → 返回 `None`（2.x 无直接 fork）。
3. `directory = await self._session_directory(c, prefix, session_id)`；
4. body：`{"messageID": message_id}` 仅当 `message_id` 非空；`name` 不是 1.x fork 支持的字段，不要硬塞。
5. `POST /session/{id}/fork`，带 `params={"directory": str(directory)}`；
6. 解析 JSON（`_require_json_or_no_content` / `_optional_json`），取 `id` / `title` / `directory`；
7. 返回：
   ```python
   {"sessionId": new_id, "provider": "opencode", "sourceSessionId": session_id,
    "title": title or name or new_id, "cwd": directory}
   ```
8. 404/405/501/HTML → 返回 `None`；其他 HTTP 错误向上抛。

### C. daemon `session.fork`

在 `handle_command` 增加分支：

```python
elif cmd == "session.fork":
    sid = str(frame.get("sessionId") or "")
    if not sid:
        raise ValueError("缺少会话 ID")
    fork_fn = getattr(adapter, "fork_session", None)
    if fork_fn is None:
        raise ValueError("当前适配器不支持原生 fork")
    meta = await fork_fn(
        session_id=sid,
        last_turn_id=str(frame.get("lastTurnId") or "") or None,
        message_id=str(frame.get("messageId") or "") or None,
        name=str(frame.get("title") or "") or None,
    )
    if not meta:
        raise ValueError("上游未接受 fork（可能版本不支持或会话不存在）")
    await send_back({
        "type": "SessionForked",
        "provider": provider,
        "sourceSessionId": sid,
        **meta,
    })
```

注意：`fork_fn` 的参数因 adapter 而异（Codex 不吃 message_id，OpenCode 不吃 last_turn_id）。不要给两个 adapter 传对方不认识的参数；用 `inspect.signature` 或按 provider 分支判断，保持简单。

如果 `meta["cwd"]` 存在，调用 `self._remember_session_checkout(provider, meta, new=True)`（参考 `session.open` 分支）并写入返回帧；不要伪造。

### D. 测试

新建 `test_native_fork.py`：

1. Codex fork：
   - fake `_ensure_proc`，`call` 返回 `{"thread":{"id":"thr-new","name":"Branch","cwd":"/tmp/repo"}}`；
   - 断言调用 `thread/fork` 参数含 `threadId`、`excludeTurns`、可选 `lastTurnId`/`name`；
   - 断言返回新 id/title/cwd。
2. Codex fork 结果缺 id → `None`；`JsonRpcError(-32601)` → `None`。
3. OpenCode 1.x fork：
   - MockTransport 断言 `POST /session/{id}/fork?directory=...`、body `{"messageID":"msg-1"}`；
   - 返回 `{"id":"ses-new","title":"Branch"}` → 正确 meta。
4. OpenCode 2.x fork → `None`，不发 POST。
5. daemon：
   - fake adapter `fork_session` 返回 meta；`session.fork` 发 `SessionForked`，字段含 source/new/provider；
   - adapter 没有 `fork_session` → 错误帧；
   - adapter 返回 None → 错误帧。
6. 不启真实进程/服务。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_native_fork.py tests/test_agent_node.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 根 `.venv` 全量应保持 331+ passed；若只剩既有环境失败，标注。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
