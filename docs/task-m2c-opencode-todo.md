# M2c 任务：OpenCode todo 持久化 + 上下文读取增强

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `06155d6`，M1a/M1b/M2a/M2b 已提交。
> 目标：让 OpenCode 的 todo 在重新打开会话/刷新后还能恢复；上下文用量优先读 2.x 的 active context 接口，拿不到再退回现有消息推断。

## 允许改动

- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_opencode_todo.py`（新建）
- `agent-node/tests/test_agent_node.py`（如需补 history 用例）
- `src/stores/fleet.ts`
- `src/types/fleet.ts`
- `tests/fleet.test.mjs`（如需补 history todo 用例）

## 明令禁止

- 不改 Codex adapter、前端组件/样式、backend。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”；旧断言依赖“history 不带 todos”的，按新行为更新并保留业务语义。

## 现状

- OpenCode 已有 `get_context_usage()`：从最近 assistant message 的 tokens 推断；2.x 有 `GET /api/session/{id}/context`（返回 active context messages），但未使用。
- OpenCode 1.x 有 `GET /session/{id}/todo?directory=...`，返回 `Todo[]`；2.x 研究文档里对应 `GET /api/session/{id}/todo`（1.19.6 OpenAPI 没有，需 404 回退）。
- 前端 `todosBySession` 目前只由 `TodoUpdated` 事件写入；重新打开会话/刷新后没有 todo 快照。
- `SessionHistory` 帧目前只带 messages/cursor/model 字段。

## 实现要求

### A. OpenCodeAdapter.get_todo

新增：

```python
async def get_todo(self, *, session_id: str) -> list[dict[str, Any]] | None:
```

行为：

1. `_detect_api_prefix` 得到 `prefix`，`_session_directory` 得到 directory。
2. 候选端点：
   - `prefix == "/api"`：`GET /api/session/{id}/todo`；若 404/405/501，回退 `GET /session/{id}/todo?directory=...`。
   - `prefix == ""`：`GET /session/{id}/todo`，带 `directory` query。
3. 用 `_optional_json` / `_require_json_or_no_content` 解析；`None` 表示不支持/404，返回 `None`；空数组是合法结果。
4. 响应可能是 `{"data":[...]}` 或直接数组；兼容两者。
5. 归一化每项：
   - `id`: 优先 `id`，没有就用 `str(index)`
   - `content`: `content` / `title` / `text`
   - `status`: 映射 `in_progress|in-progress|running` → `in_progress`，`done|completed` → `completed`，`cancelled|canceled|skipped` → `cancelled`，其余 `pending`
   - `priority`: 保留 `priority`（high/medium/low）如有
6. 非法/空内容项跳过；不要因单项异常抛整个请求。

在 `probe()` capabilities 增加 `"todos"` 已有？当前 caps 已含 `"todos"`（保留）。不需要改。

### B. 上下文读取增强

`get_context_usage`：

- 若 `prefix == "/api"`，先 `GET /api/session/{id}/context`（timeout 4s，`_optional_json`）：
  - 取 `data` 数组（或直接数组）；
  - 从后往前找 assistant 消息（`type/role == "assistant"`，有 `tokens`，无 `error`/`summary`）；
  - 用现有 `_context_usage(info, fallback_model)` 计算；
  - 拿到就返回；拿不到/非 JSON/404 再走现有 `_history_items` 逻辑。
- 不要改变 1.x 的现有行为。
- 不要因为 context 端点失败而让 `session.context.read` 报错；仍返回 `None` 或历史推断值。

### C. daemon 在 history 帧带 todos

`session.history` 分支：

- 只在 **首屏**（`not before`）请求 todo，避免分页重复请求。
- `if hasattr(adapter, "get_todo")`：
  - `await asyncio.wait_for(adapter.get_todo(session_id=sid), timeout=3)`；
  - 异常/超时 → `todos = None`，不要影响 history。
- 在 `SessionHistory` 帧中增加 `"todos": todos`（仅当 `todos is not None`）。
- 分页/更早页不请求 todo，不加字段。

### D. 前端 history 接收 todos

`src/types/fleet.ts` 的 `FleetWsEvent` 增加 `todos?: TodoItem[]`（或复用已有类型）。

`src/stores/fleet.ts` 的 `SessionHistory` 分支：

- 在 `if (!frame.beforeCursor && Array.isArray(frame.todos))` 时：
  - `todosBySession.value = { ...todosBySession.value, [k]: frame.todos }`
- 不要覆盖正在运行回合由 `TodoUpdated` 推送的更新：如果 `frame.requestId` 是旧请求或 `frame.beforeCursor`，跳过；如果当前 `runningBySession[k]` 有值，保留现有 todos（或仅在现有为空时写入），避免历史快照回退实时计划。
- 空数组是合法结果，应清空该会话 todos。

### E. 测试

1. `test_opencode_todo.py`（MockTransport）：
   - 1.x：`/session/{id}/todo` 返回数组 → 归一化正确（status/priority/id/content）。
   - 1.x 404 → `None`。
   - 2.x：`/api/session/{id}/todo` 返回 `{"data":[...]}` → 正确；404 时回退 `/session/{id}/todo`。
   - 空数组 → `[]`，不是 `None`。
2. `get_context_usage`：
   - 2.x `/api/session/{id}/context` 返回 assistant tokens → 优先使用该值，不调用 `/message`。
   - 2.x context 404/HTML → 回退 `/message` 历史推断。
3. daemon：
   - fake adapter `get_todo` 返回列表，`session.history` 首屏帧含 `todos`。
   - `get_todo` 抛超时/异常，history 仍返回且无 `todos` 字段。
   - `beforeCursor` 分页帧不带 todos。
4. 前端：
   - `SessionHistory` 带 todos 时 `todosBySession` 更新；
   - `beforeCursor` 或运行中不覆盖；
   - 空数组清空。
   若前端测试成本高，至少加纯函数/现有 fixture 断言，并在汇报中说明。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_opencode_todo.py tests/test_agent_node.py tests/test_adapters_and_transfer.py -q
.venv/bin/python -m pytest tests/ -q

cd ..
npm run test:fleet
npm run build
```

- 全量若只剩 `alembic` e2e 既有失败，标注即可。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
