# M1b 任务：Pending Form 交互在重连/快照后不丢

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `fbd12b4`，M1a 已提交。
> 目标：审批已有 `pendingApprovals` 回放；本任务补上 **表单/提问（FormRequest）** 的 pending 回放与快照后重挂，保证页面刷新、断线重连、切换会话再回来时，未提交的表单还在且能提交。

## 允许改动

- `agent-node/agent_node/daemon.py`
- `src/stores/fleet.ts`
- `src/types/fleet.ts`
- `agent-node/tests/test_agent_node.py` 或新增 `agent-node/tests/test_pending_forms.py`
- `tests/fleet.test.mjs` 或新增前端 store 测试（若现有测试基建可复用）

## 明令禁止

- 不改 adapter（`codex.py` / `opencode.py` / `codex_server_requests.py`）。
- 不改 backend、Vue 组件、样式。
- 不 commit、不 push。
- 不做无关重构；不改现有断言来“让它过”。
- 不新增依赖。

## 现状

- 审批：`AgentNodeDaemon._pending_approval_events` 在 `session.subscribe` 的 `SessionStreamReplay.pendingApprovals` 中回放；前端 `applyStreamReplay` 的 `refreshApprovals()` 会 dismiss 旧卡并重放。
- 表单：前端已有 `pendingFormsById`、`FormRequest`/`FormResolved` 处理、`form.reply` 命令；但 daemon 不保存 pending form，`SessionStreamReplay` 没有 `pendingForms`，所以刷新/快照后表单丢失。
- 快照：`requestSnapshotHistory` 会替换消息列表；即使 replay 时把表单挂到临时 assistant 消息，快照提交后也可能丢。需要从 `pendingFormsById` 重新挂回。

## 实现要求

### A. daemon 记录 pending form

1. 在 `AgentNodeDaemon.__init__` 增加：
   ```python
   self._pending_form_events: dict[tuple[str, str, str], dict[str, Any]] = {}
   ```
   key = `(provider, sessionId, formId)`。
2. `_build_run_callbacks.on_event`：
   - 收到 `evt["type"] == "FormRequest"` 且有 `sessionId`/`formId`：存入 `_pending_form_events`，并补 `provider`。
   - 收到 `evt["type"] == "FormResolved"` 且有 `sessionId`/`formId`：删除对应 key。
   - 仍按原样 `await self._send_ws(...)`；不要改变事件顺序。
3. `session.subscribe` 的 `SessionStreamReplay` 增加：
   ```python
   "pendingForms": [event for (p, s, _), event in self._pending_form_events.items()
                    if p == provider and s == sid],
   ```
4. `form.reply` 命令：
   - 在调用 `adapter.reply_form` 成功后删除对应 pending（失败也应在 `finally` 删除，避免僵尸）。
   - 仍发送 `FormResolved`。
5. 会话关闭/删除时清理该会话的 pending forms（在现有 session.close/session.delete 分支里顺手 pop，避免泄漏）。

### B. 前端类型与回放

1. `src/types/fleet.ts` 的 `FleetWsEvent` 增加 `pendingForms?: FleetWsEvent[]`（紧挨 `pendingApprovals`）。
2. `src/stores/fleet.ts`：
   - 新增 `dismissSessionForms(sKey, keep: Set<string>)`：
     - 找到 `pendingFormsById` 中属于该 session 且不在 keep 的表单；
     - 从 `pendingFormsById` 删除；
     - 从 `messagesBySession[sKey]` 的 `forms` 数组中移除。
   - `applyStreamReplay` 增加 `refreshForms()`：
     ```ts
     const refreshForms = () => {
       if (!Array.isArray(frame.pendingForms)) return
       dismissSessionForms(sKey, new Set(frame.pendingForms.map(e => e.formId)))
       for (const form of frame.pendingForms)
         applyWsEvent({ ...form, nodeId, provider, sessionId: frame.sessionId })
     }
     ```
   - `snapshotRequired` 分支与正常 replay 分支都要调用 `refreshForms()`（与 `refreshApprovals()` 并列）。
3. 快照后重挂：
   - `finishSnapshotHistory` 成功提交后，调用一个 `reapplyPendingForms(sKey)`：
     - 从 `pendingFormsById` 取 `status === 'pending'` 且属于该 session 的表单；
     - 若消息列表里没有挂载，挂到最后一条 assistant 消息；没有 assistant 消息时创建一条仅含 `forms` 的 assistant 消息（`streaming: false`，runId/requestId 用表单里的）。
   - 这一步保证 `requestSnapshotHistory` 替换消息后，pending 表单仍可见。
4. 不改 `FormRequest`/`FormResolved` 的现有字段与组件 props。

### C. 测试

至少覆盖：

1. **daemon**：
   - `on_event` 收到 `FormRequest` 后，`session.subscribe` 返回的 `pendingForms` 含该事件。
   - `FormResolved` 后不再返回。
   - `form.reply` 成功后 pending 被清理。
   - 不同 session 的 form 不串。
2. **前端 store**（若现有 node 测试可驱动 WS frame）：
   - `SessionStreamReplay` 带 `pendingForms` 时，`pendingFormsById` 有该表单；
   - 后续 replay 不带该 form 时被 dismiss；
   - 模拟 snapshot/消息替换后，`reapplyPendingForms` 能重新挂回。
   - 如果前端测试基建成本太高，至少加一个纯函数测试（把 reapply 逻辑抽成可测函数），并在汇报中说明。
3. 现有测试不得放宽；如旧断言依赖“表单不落 pending”，按新行为更新并保留业务断言。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_agent_node.py tests/test_pending_forms.py -q
.venv/bin/python -m pytest tests/ -q

cd ..
npm run build
```

- 全量 `tests/` 若只剩 `alembic` e2e 既有失败，标注即可。
- `npm run build` 必须过（vue-tsc 类型检查）。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
