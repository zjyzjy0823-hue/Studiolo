# M2b 任务：Codex 事件补全（reasoning / MCP progress / patchUpdated）

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `16e5ae3`，M1a/M1b/M2a 已提交。
> 目标：把 Codex 已经发出、但 adapter 目前丢弃的三类事件接进现有 UI 事件模型，不新增前端事件类型。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/tests/test_codex_events.py`（新建）
- `agent-node/tests/test_adapters_and_transfer.py`（如需补现有断言）

## 明令禁止

- 不改前端、backend、OpenCode adapter、daemon。
- 不新增前端不认识的 event type；只用现有 `ThoughtDelta` / `ToolCallUpdate` / `TodoUpdated` / `DiffSnapshot` / `TokenUsage`。
- 不 commit、不 push；不新增依赖；不做无关重构。
- 不改现有断言来“让它过”；如现有断言依赖旧行为，按新行为更新并保留业务语义。

## 现状

`CodexAdapter._dispatch_notification` 已处理：

- `item/reasoning/summaryTextDelta` → `ThoughtDelta`
- `item/commandExecution/outputDelta` / `item/fileChange/outputDelta` → `ToolCallUpdate`
- `item/mcpToolCall` 的 start/completed → `ToolCallUpdate`
- `turn/plan/updated` → `TodoUpdated`
- `turn/diff/updated` → `DiffSnapshot`

未处理（本任务补）：

- `item/reasoning/textDelta`：完整思考文本，和 `summaryTextDelta` 可能重复。
- `item/mcpToolCall/progress`：MCP 工具进度消息。
- `item/fileChange/patchUpdated`：文件补丁增量。
- `item/plan/delta`：experimental，`turn/plan/updated` 已是完整快照；本任务只记录日志，不造 Todo，避免重复/错序。

## 实现要求

### A. reasoning 去重

`ActiveTurn` 增加：

```python
reasoning_summary_ids: set[str] = field(default_factory=set)
reasoning_text_ids: set[str] = field(default_factory=set)
```

`_dispatch_notification`：

- `item/reasoning/summaryTextDelta`：
  - `item_id = params.get("itemId")`；
  - emit `ThoughtDelta`（保持现状）；
  - 把 `item_id` 加入 `reasoning_summary_ids`。
- `item/reasoning/textDelta`：
  - 如果 `item_id` 已在 `reasoning_summary_ids` 或 `reasoning_text_ids`，忽略（避免同一段思考重复）；
  - 否则 emit `ThoughtDelta`，加入 `reasoning_text_ids`。
- 无 `itemId` 时按 `contentIndex` 或 `""` 作为 key；不要因为缺字段抛错。

### B. MCP progress

`item/mcpToolCall/progress`：

- `item_id = params.get("itemId")`；
- `message = params.get("message")`；
- 在 `active.tools` 找 metadata；emit `ToolCallUpdate`：
  - `status="running"`
  - `name`/`title` 用已存 metadata，缺省 `mcpToolCall`
  - `delta_output=message`
  - 带 `sessionId/runId/requestId`（复用现有 `emit` helper）
- 没有 `message` 就忽略。

### C. fileChange patchUpdated

`item/fileChange/patchUpdated`：

- `changes = params.get("changes") or []`，每项形如 `{"path": "...", "kind": "...", "diff": "..."}`。
- 新建纯函数 `_diff_snapshot_from_patch(changes) -> dict`：
  - `files`: `path`、`status`（kind 映射：add→A、delete→D、update→M，未知→M）、`additions`、`deletions`、`patch`（原始 diff）。
  - 统计 additions 为以 `+` 开头且非 `+++` 的行；deletions 为以 `-` 开头且非 `---` 的行。
  - 返回 `{"files": [...], "additions": total_add, "deletions": total_del}`。
- `_dispatch_notification` 中 emit：
  ```python
  {"type": "DiffSnapshot", "sessionId": thread_id, "runId": run_id_active, "requestId": req_id_active,
   "perTurn": True, **parsed}
  ```
- 空 changes 不 emit。

### D. plan delta

`item/plan/delta`：

- 只 `logger.debug` 记录 `itemId`/`delta` 长度；**不 emit**。
- 注释说明 `turn/plan/updated` 是完整快照，避免用实验性 delta 拼出错误计划。
- 不要改变现有 `turn/plan/updated` 的 `TodoUpdated` 行为。

### E. 测试

新建 `test_codex_events.py`，至少覆盖：

1. `summaryTextDelta` 后再来 `textDelta`：只发一次 `ThoughtDelta`；反过来 text 先到则 text 发一次、summary 不再发（或按实现去重，断言不重复）。
2. `textDelta` 单独：发 `ThoughtDelta`。
3. `mcpToolCall/progress`：发 `ToolCallUpdate`，`delta_output` 正确，`status="running"`。
4. `fileChange/patchUpdated`：发 `DiffSnapshot`，files/path/status/additions/deletions/patch 正确；空 changes 不发。
5. `item/plan/delta`：不发事件，`caplog` 有 debug；随后 `turn/plan/updated` 仍发 `TodoUpdated`。
6. 事件 turnId 不匹配当前 active turn：全部忽略（沿用现有过滤逻辑）。

测试用 `CodexAdapter` + `ActiveTurn` + `_dispatch_notification` 直接调用，不启真实进程。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_codex_events.py tests/test_adapters_and_transfer.py -q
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
