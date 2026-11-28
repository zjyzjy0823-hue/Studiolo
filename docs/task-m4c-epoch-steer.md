# M4c 任务：epoch 快照补齐 pendingForms/todos + 忙时自动 steer

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `c4dbd26`。
> 目标：补齐 epoch 模式断线重连的待处理表单/审批/todo；`prompt.send` 撞上运行中时自动降级为 steer，而不是直接报错。

## 允许改动

- `agent-node/agent_node/daemon.py`
- `src/services/sessionSync.ts`
- `src/stores/fleet.ts`
- `agent-node/tests/test_pending_forms.py`
- `agent-node/tests/test_agent_node.py`
- `tests/fleet.test.mjs`

## 明令禁止

- 不改其他 adapter/backend。
- 不改现有断言来“让它过”；旧断言与新增行为冲突时按业务语义更新。
- 不新增依赖；不 commit/push；不做无关重构。

## A. epoch 快照补齐（daemon）

`daemon._read_session_replay` 的 snapshot 分支（`if epoch is None:`）返回：

```python
{
  ...,
  "pendingForms": [...],
  "pendingApprovals": [...],
  "todos": [...],
}
```

- `pendingForms`：当前 `self._pending_form_events` 中 `(provider, session_id)` 匹配的事件；
- `pendingApprovals`：`self._pending_approval_events` 中匹配的事件；
- `todos`：
  - `get_todo = getattr(adapter, "get_todo", None)`；
  - 有则 `await asyncio.wait_for(get_todo(session_id=session_id), timeout=3)`；
  - `None`/异常/超时 → `[]`；
  - 无则 `[]`。
- 只在 snapshot 分支加；events 分支不变。
- 不要把这些字段塞进 `snapshot` 里（`snapshot` 是 `asdict(windowed)`，保持纯消息结构）。

## B. sessionSync 合并顶层字段

`src/services/sessionSync.ts` 的 `readSnapshot`：

- `result` 除 `epoch/lastSeq/snapshot` 外，允许 `pendingForms?`、`pendingApprovals?`、`todos?`；
- `opts.apply` 的第二个参数改为 `{...result.snapshot, pendingForms: result.pendingForms ?? [], pendingApprovals: ..., todos: ...}`；
- 不改变 `lastSeqBySession` 逻辑。

## C. 前端应用快照字段

`src/stores/fleet.ts` 的 `openEpochSession`：

- `snapshot` 类型增加 `pendingForms?: FleetWsEvent[]`、`pendingApprovals?: FleetWsEvent[]`、`todos?: TodoItem[]`；
- 在 `applyWsEvent(SessionHistory...)` 前后：
  ```ts
  if (Array.isArray(snapshot.pendingForms)) {
    dismissSessionForms(sKey, new Set(snapshot.pendingForms.map(f => f.formId).filter(...)))
    for (const form of snapshot.pendingForms) applyWsEvent({ ...form, nodeId: sess.nodeId, provider: sess.provider, sessionId: sess.sessionId })
  }
  if (Array.isArray(snapshot.pendingApprovals)) { 同上 dismissSessionApprovals + applyWsEvent }
  if (Array.isArray(snapshot.todos)) {
    todosBySession.value = { ...todosBySession.value, [sKey]: snapshot.todos }
  }
  ```
- 注意：空数组也要执行 dismiss（服务端已无 pending）；不要只在 `length > 0` 时执行；
- 不要覆盖运行中已有的实时 todo（如果 `runningBySession[sKey]` 且 `todosBySession[sKey] !== undefined`，可保留现有；参考 `SessionHistory` 逻辑）。

## D. prompt.send 忙时自动 steer

`daemon.handle_command` 的 `prompt.send` 分支：

```python
if self._session_busy(run_key):
    raise ValueError("当前会话已有任务运行中")
```

改为：

1. `steer_fn = getattr(adapter, "steer", None)`；
2. 有 `steer_fn`：
   - `ok = await steer_fn(session_id=sid, text=text)`；
   - 成功：`send_back({"type": "SteerAccepted", "sessionId": sid, "code": "", "message": "已转为插话"})`；**不要**再启动新 turn；直接 return；
   - 失败：`send_back({"type": "SteerRejected", ... "code": "not_redirected", "message": "当前会话运行中，插话未被接受"})`；return；
   - 异常：`SteerRejected` code `failed`，message 截断 200；
3. 无 `steer_fn`：保留原 `ValueError("当前会话已有任务运行中")`。

注意：

- 这段在 `_claim_prompt_command` 之后、`_active_runs.add` 之前；不要再创建 checkpoint / stream；
- `text` 已在前文解析；不要重复 materialize attachments；
- 只对 `prompt.send` 生效，`handoff.send` 不自动 steer（保持原样）。

## E. 测试

1. `test_pending_forms.py`：
   - `session.snapshot`（epoch）返回 `pendingForms` 包含当前会话表单、不包含其他会话；
   - `todos` 来自 fake adapter `get_todo`；超时/异常返回 `[]`。
2. `test_agent_node.py`：
   - fake adapter 带 `steer` 返回 True；会话 busy 时发 `prompt.send` → 收到 `SteerAccepted`，且没有新的 `prompt.send` 运行；
   - `steer` 返回 False → `SteerRejected` code `not_redirected`；
   - adapter 无 `steer` → `Failed`/`node_execution_error`，消息含“已有任务运行中”。
3. `tests/fleet.test.mjs`：
   - 构造 epoch snapshot 响应（或直接测试 store 的 apply 路径）带 `pendingForms`/`todos`，断言表单卡片和 todo 恢复；
   - 空数组会清空旧表单/todo。
   如果 epoch HTTP 测试成本太高，至少加一个纯 store 单元测试覆盖 `applyWsEvent`/`todosBySession` 的合并；不要只测后端。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_pending_forms.py tests/test_agent_node.py -q
cd ..
npm run test:fleet
npm run build
cd agent-node && ../.venv/bin/python -m pytest tests/ -q
```

- 全量应保持 470+ passed。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
