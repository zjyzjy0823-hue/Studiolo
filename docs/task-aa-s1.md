# 任务 S1 · Antigravity ACP 适配器：核心链路

## 背景（已核实，别重新推导）

- 现有 `agent-node/agent_node/adapters/antigravity.py` 是 48 行 stub：`SubprocessCliAdapter` + `args_template=("run",)`，而 `agy` 没有 `run` 子命令，功能上完全不可用。
- 唯一规格：`docs/spec-antigravity-acp.md`（协议事实全部来自本机 agy 1.5.18/19 实测）。本阶段只做该 spec 的 **P1 部分**。
- 本机 `agy` 1.5.19 支持 `agy acp`（stdio JSON-RPC）。

## 必读

1. `docs/spec-antigravity-acp.md` 第 3、4.1、4.2、4.3、4.6、4.8、5.1 节
2. `agent-node/agent_node/adapters/base.py`（`AgentAdapter` 抽象接口、`AdapterProbe`、事件常量）
3. `agent-node/agent_node/adapters/cli_base.py` 与 `jsonrpc.py`（复用 `StdioJsonRpcProcess`，不要另写一个 JSON-RPC 传输）
4. `agent-node/agent_node/adapters/hermes_ws.py`（同为「外部进程 + 事件映射」的适配器，照它的写法与错误风格）
5. `agent-node/agent_node/daemon.py` 里调用 adapter 的位置（只读，不改）

## 本阶段范围

**新增** `agent-node/agent_node/adapters/acp_support.py`（纯函数，无 IO）：
- `parse_version(str) -> tuple[int,...]`、`version_at_least(v, minimum)`
- `normalize_usage(raw) -> dict`（按 spec 4.6.2 的公式：`total = input + cachedRead + output`，`thought` 单列不计入 total）
- `normalize_tool_call(params) / normalize_tool_update(params) -> dict`（callId/name/title/kind/status/input/output，status 映射见 spec 4.6 表）
- `extract_diff_content(content_list) -> str | None`（`type == "diff"` 取 `newText`）

**重写** `agent-node/agent_node/adapters/antigravity.py`，实现 `AgentAdapter` 全部抽象方法：
- `probe()`：`shutil.which` + `agy --version`（4s 超时）+ `agy acp --help` 含 `acp`；版本低于 `minVersion`（默认 1.5.1）返回 `status="error"`；**probe 里禁止 `initialize` / `session/new`**（spec 4.3 第 6 条）
- `_ensure_acp()`：`StdioJsonRpcProcess` + `initialize`（参数见 spec 4.3，**不要 advertise `fs.writeTextFile`**）+ 校验 `agentInfo`；进程死了重建
- `open_session()`：新会话走 `session/new`（本阶段够用；已有 sessionId 走 `session/load`）
- `get_history()`：本阶段只要能拿到 `session/load` 重放的文本消息（折叠规则粗糙可接受，S2 细化）
- `list_sessions()`：本阶段实现 `session/list` 基本分页，`allowed_roots` 过滤可先做前缀校验
- `send_prompt()`：`Accepted` → `session/prompt`（`timeout=None`）→ 流式事件 → `Completed`/`Failed`；`stopReason in (cancelled, canceled)` → `Failed(code="cancelled")`；prompt > 128 KiB 直接 `ValueError("agy_prompt_too_large")` 不发送
- 事件映射：`agent_message_chunk`→`TextDelta`、`agent_thought_chunk`→`ThoughtDelta`、`tool_call`/`tool_call_update`→`ToolCall`/`ToolCallUpdate`、`usage_update`→`ContextUsage`（映射表见 spec 4.6）
- `cancel()`：`session/cancel`
- `close()`：停进程
- 构造函数接受 spec 4.2 的配置项（`command/args/geminiDir/appDataDir/clientInfo/dangerouslySkipPermissions/minVersion/env`），全部有默认值；`registry.py` 本阶段**不改**
- 其余抽象方法（`set_session_model` / `reply_form` / `rename_session` 等）：先给最小可用实现或返回空结构，S2/S3 补

**新增** `agent-node/tests/fixtures/fake_agy_acp.py`：按 spec 5.1 的假 ACP server（NDJSON JSON-RPC，覆盖 initialize / session/new / session/prompt / session/resume / session/load / session/list / session/cancel）

**新增** `agent-node/tests/test_antigravity_acp_core.py`：覆盖
- probe：二进制缺失→`unavailable`；`--version` 1.4.9→`error`；1.5.18→`ready` 且 capabilities 含 `chat/history/approval/models/session-effort/context-usage`
- 握手与事件：一次 prompt 产生 TextDelta、ThoughtDelta、ToolCall、ToolCallUpdate、TokenUsage、ContextUsage、Completed
- 取消 → `Failed(code="cancelled")`
- usage 归一公式（input+cached+output）
- 128 KiB 保护
- 进程崩溃后 `_ensure_acp` 能重建

## 禁止

1. 不改 `daemon.py`、`registry.py`、其他适配器、`backend/`、`src/`（前端）
2. 不加第三方依赖
3. 不 commit、不 push、不改版本号
4. 不在 probe 里做深度初始化
5. 不把 `:8877` 网关写进代码（Adapter 不设置 `CLOUD_CODE_URL`）

## 门禁

```bash
cd agent-node && .venv/bin/python -m pytest -q tests/test_antigravity_acp_core.py
cd agent-node && .venv/bin/python -m pytest -q
```

基线：全量 **481 passed / 1 failed**（`test_e2e_publish_and_download_against_backend_app`，缺 `alembic`，既有失败）。本阶段结束后必须仍是 `1 failed` 且失败集合不变、总数增加。

## 交付格式

```
## 改动文件
- path:line — 一句话
## 门禁结果
- 命令 → 实际输出摘要（pytest 最后一行）
## 与 SPEC 不一致 / 已知缺口
- 无 / 逐条
## 若中途无法继续
- 停在哪一步、下一步从哪继续
```
