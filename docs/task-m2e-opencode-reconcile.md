# M2e 任务：OpenCode v2 断流对账 + durable 水位

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `e222c59`，M2d 已提交。
> 目标：v2 全局事件流关闭时，不再立刻报 `stream_closed`；先用 durable history 的 `after` 水位对账，确认 turn 是否已经成功/失败/中断，避免“其实完成了但 UI 报失败”。

## 允许改动

- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/tests/test_opencode_stream_reconcile.py`（新建）
- `agent-node/tests/test_adapters_and_transfer.py`（如需补现有断言）

## 明令禁止

- 不改前端、backend、Codex adapter、daemon。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”；旧断言依赖“流一关就 Failed”的，按新行为更新并保留业务语义。

## 现状

`_send_prompt_v2`：

- `async with c.stream("GET", f"{serve_url}/api/event")` 读全局 SSE；
- 收到 `session.execution.succeeded/failed/interrupted` 时 emit Completed/Failed 并 return；
- 循环结束后如果没收到终端事件，直接 emit `Failed(code="stream_closed")`。

问题：全局 `/api/event` 是 volatile 的；流断开时 turn 可能已在服务端完成，但客户端没收到终端事件，导致 UI 误报失败。

2.x 有：

- `GET /api/session/{id}/history?after={seq}&limit={n}` → `{"data":[SessionDurableEvent...],"hasMore":bool}`；
- durable event 可能带 `durable.seq`；
- 终端事件类型：`session.execution.succeeded` / `session.execution.failed` / `session.execution.interrupted`。

## 实现要求

### A. 记录水位

在 `_send_prompt_v2` 内维护：

```python
last_seq: int | None = None
```

每解析一个事件：

- 优先 `evt.get("durable", {}).get("seq")`；
- 其次 `data.get("durable", {}).get("seq")`；
- 如果是正整数，更新 `last_seq`。
- 不要因为 seq 缺失影响事件处理。

### B. 断流对账

新增方法：

```python
async def _reconcile_v2_terminal(
    self, client: httpx.AsyncClient, *, session_id: str, after: int | None
) -> dict[str, Any] | None:
```

行为：

1. `GET /api/session/{session_id}/history`，参数：
   - `limit=100`；
   - `after=str(after)` 仅当 `after` 是正整数；
2. 用 `_optional_json` 解析；非 JSON/404/503/异常 → 返回 `None`。
3. 取 `data` 列表（或直接列表）；从后往前找终端事件：
   - `session.execution.succeeded` → `{"status":"succeeded"}`
   - `session.execution.failed` → `{"status":"failed","error":event.get("data",{}).get("error")}`
   - `session.execution.interrupted` → `{"status":"interrupted"}`
4. 找到就返回对应 dict；没有就返回 `None`。
5. 不要在这里 emit；保持纯查询，便于测试。

`_send_prompt_v2` 循环结束后：

```python
terminal = await self._reconcile_v2_terminal(c, session_id=session_id, after=last_seq)
if terminal:
    if terminal["status"] == "succeeded":
        await emit({"type": "Completed", ...})
    elif terminal["status"] == "interrupted":
        await emit({"type": "Failed", "code": "cancelled", ...})
    else:
        message, code = _failure_from_error(terminal.get("error"))
        await emit({"type": "Failed", "code": code, ...})
    return
```

- 只有对账拿不到终端时，才保留现有 `stream_closed` Failed。
- `session_id`/`run_id`/`request_id` 字段与现有 emit 一致。
- 不要在成功对账后重复 emit 之前已经发过的 Completed/Failed；循环内 return 的路径不受影响。

### C. 测试

新建 `test_opencode_stream_reconcile.py`，用 MockTransport：

1. 全局 `/api/event` 先给一个 `session.text.delta`（含 `durable.seq=7`）然后正常结束；
   `/api/session/{id}/history?after=7` 返回 `session.execution.succeeded` → 最终事件是 `Completed`，不是 `Failed(stream_closed)`。
2. history 返回 `session.execution.failed` → 最终 `Failed`，message 来自 error。
3. history 返回 `session.execution.interrupted` → 最终 `Failed`，code `cancelled`。
4. history 为空 / 404 / 503 / HTML → 最终仍是 `Failed(stream_closed)`。
5. history 请求带 `after=7`；没有 seq 时不带 `after`。
6. 正常流内收到 `session.execution.succeeded` → 不额外请求 history（断言请求列表里没有 history）。

测试可复用现有 `_send_prompt_v2` SSE 测试模式；不启真实服务。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_opencode_stream_reconcile.py tests/test_adapters_and_transfer.py -q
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
