# M3a 任务：Codex MCP 状态读面

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `9c0444a`。
> 目标：把 Codex 的 `mcpServerStatus/list` 接进现有 `mcp.list` / `McpSnapshot` UI；先做只读状态，不做连接/断开。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/tests/test_codex_mcp.py`（新建）
- `agent-node/tests/test_adapters_and_transfer.py`（如需补现有断言）

## 明令禁止

- 不改前端、backend、daemon、OpenCode adapter。
- 不改 `mcp.list` 协议；daemon 已经调用 `adapter.list_mcp_servers()`。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## 现状

- daemon `mcp.list` 已经调用 `adapter.list_mcp_servers()`，返回 `McpSnapshot.servers`；前端 `McpServerInfo` 是 `{name, status?, tools?: string[], error?}`。
- `CodexAdapter` 没有 `list_mcp_servers`，所以 Codex 的 MCP 面板为空。
- 本机 `codex app-server` 实测 `mcpServerStatus/list` 返回：
  ```json
  {"data": [
    {"name":"codex_apps","runtimeStatus":null,"tools":{"tool_a":{...}},"toolsError":null,
     "resources":[...],"authStatus":"unsupported"}
  ]}
  ```
  `runtimeStatus` 可能是字符串/null；`tools` 是 map；`toolsError` 可能是字符串/对象。

## 实现要求

### A. CodexAdapter.list_mcp_servers

新增：

```python
async def list_mcp_servers(self) -> list[dict[str, Any]]:
```

行为：

1. `proc = await self._ensure_proc()`；
2. `result = await proc.call("mcpServerStatus/list", {"detail": "full"}, timeout=10)`；
3. 取 `result.get("data", [])`，非列表返回 `[]`；
4. 归一化每项：
   - `name`: `name` / `serverName`，空则跳过；
   - `status`: `runtimeStatus` 如果是非空字符串；否则 `"available"`（有 `tools` 或 `resources`）或 `"unknown"`；
   - `tools`: `tools` 是 dict → `sorted(keys)`；list → 字符串项；否则省略；
   - `error`: `toolsError` 如果是 str → 原样；dict → `json.dumps(..., ensure_ascii=False)[:300]`；否则省略；
   - 保留 `resources` 数量可选，不要求。
5. 不要抛出未处理异常：`JsonRpcError(-32601)` / 超时 / 解析异常 → 返回 `[]`，并 `logger.debug`。
6. 不修改 `probe()` capabilities；`mcp` 能力已存在。

### B. 测试

新建 `test_codex_mcp.py`：

1. 正常返回：两个 server，一个 `runtimeStatus="ready"` + tools map，一个 null + resources；断言 name/status/tools 顺序。
2. `toolsError` 字符串/对象都映射到 `error`。
3. 空 `data` → `[]`。
4. 上游 `JsonRpcError(-32601)` → `[]`，不抛。
5. 超时/异常 → `[]`，不抛。
6. 非 dict 项跳过。

测试用 fake `_ensure_proc()`（monkeypatch 返回 Mock，`call` AsyncMock），不启真实进程。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_codex_mcp.py tests/test_adapters_and_transfer.py -q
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
