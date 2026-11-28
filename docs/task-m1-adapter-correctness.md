# M1 任务：Codex / OpenCode 适配器正确性（Phase 0 + Phase 1）

> 执行者：Codex CLI
> 基线：分支 `feat/codex-opencode-native`，文档 commit `0a97f6b`，代码未改。
> 规格：`docs/spec-codex-opencode-native.md` 第 3–6 章；清单：`docs/inventory-codex-opencode-native.md`；勾选：`docs/checklist-codex-opencode-native.md` Phase 0/1。

## 目标

只做 **Phase 0（契约快照/探针骨架）+ Phase 1（P0 正确性）** 的 **agent-node 适配器层**。
不做 Phase 2/3 功能，不改前端，不改 backend，不做产品层 interaction store。

完成后必须做到：

1. Codex 服务端请求按**精确 method** 回正确形状，未知阻塞请求返回 `-32601`，不挂起。
2. Codex 收到 `serverRequest/resolved` / `error` 不再让 UI 悬空或丢错误。
3. OpenCode 权限应答字段是 `reply`（不是 `decision`）；描述字段正确。
4. OpenCode 1.x/2.x 代际不再只靠 `/api` 前缀判断。
5. OpenCode 1.x `question.asked` 不再伪成功；有 reply/reject 路径。
6. OpenCode 写操作对 `200 text/html` 不再静默成功。
7. 有可复跑的契约快照/单测，证明上面 6 条。

## 允许改动的文件

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/adapters/codex_server_requests.py`（新建）
- `agent-node/agent_node/adapters/jsonrpc.py`
- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/tests/test_codex_server_requests.py`（新建）
- `agent-node/tests/test_opencode_protocol.py`（新建）
- `agent-node/tests/test_contract_snapshots.py`（新建）
- `agent-node/scripts/capture_contracts.py`（新建）
- `agent-node/tests/fixtures/codex/protocol.json`（新建，可由脚本生成）
- `agent-node/tests/fixtures/opencode/openapi.json`（新建，可由脚本生成）

## 明令禁止

- 不 commit、不 push、不建新分支。
- 不改 `antigravity.py`、`hermes.py`、`daemon.py`、`base.py`、前端、backend。
- 不改现有测试的断言来“让它过”；只允许新增测试/为新行为补用例。
  - **例外（规格要求，不算放宽）**：`tests/test_adapters_and_transfer.py::test_opencode_v2_protocol_adapter` 里 `perm_decisions.append((await request.json()).get("decision", ""))` 和 `assert perm_decisions == ["always"]` 断言的是旧 bug（`decision` 字段）。必须改成断言 `reply`，并保留 `["always"]` 的语义；不要为了让旧断言过而回退代码。
  - 其他现有断言不得放宽。
- 不新增第三方依赖；测试用标准库 + 已安装的 `httpx`/`pytest`。
- 不启动真实 `codex`/`opencode` 进程做测试；测试必须离线、可重复。
- 不做大规模重构、不改 unrelated 代码、不改 docs 以外的规格。

## 实现要求

### A. 契约快照（Phase 0）

1. `scripts/capture_contracts.py`：
   - `--codex-out`：从 `/tmp/codex-schema-0171`（已存在）读取 `ClientRequest.json`、`ServerRequest.json`、`ServerNotification.json`，生成一个紧凑 JSON：
     ```json
     {"version":"0.171.0","clientRequests":[...],"serverRequests":[...],"serverNotifications":[...],
      "serverRequestSchemas":{"<method>":{"params":{...},"response":{...}}}}
     ```
     只保留 method 名和 10 个 server request 的 params/response schema，不要把 4.8MB 全量 schema 塞进仓库。
   - `--opencode-out`：从 `/tmp/opencode-openapi.json` 复制为 `tests/fixtures/opencode/openapi.json`；保留完整 OpenAPI（约 468KB）。
   - 若源文件不存在，退化为调用 `codex app-server generate-json-schema` 或 `GET {url}/doc`；失败要给出明确错误，不要静默写空文件。
2. `tests/test_contract_snapshots.py`：
   - 断言 Codex 110 ClientRequest / 10 ServerRequest / 87 ServerNotification。
   - 断言 OpenCode 162 paths，且包含 `/api/info` 之外的 1.19.6 核心路径（`/session`、`/event`、`/permission/{requestID}/reply`）。
   - 断言 10 个 ServerRequest 的 response schema 存在。

### B. Codex 服务端请求路由（P0）

新建 `codex_server_requests.py`，至少提供：

```python
class UnsupportedServerRequest(Exception):
    def __init__(self, method: str, *, blocking: bool = True): ...

def normalize_decision(decision: str) -> str:
    # allow_once -> accept; allow_session/allow_trust -> acceptForSession; deny -> decline

def build_response(method: str, params: dict, decision: str,
                   *, answers: dict | None = None,
                   content: dict | None = None) -> dict: ...
```

必须覆盖：

| method | 响应 |
|---|---|
| `item/commandExecution/requestApproval` | `{"decision": "accept"|"acceptForSession"|"decline"|"cancel"}` |
| `item/fileChange/requestApproval` | 同上 |
| `item/permissions/requestApproval` | `{"permissions": {...}, "scope": "turn"|"session"}`；允许时用 `params["permissions"]`，拒绝时 `permissions={}` |
| `item/tool/requestUserInput` | `{"answers": {questionId: {"answers": [label,...]}}}`；无答案时每个问题回空数组 |
| `mcpServer/elicitation/request` | `{"action": "accept"|"decline"|"cancel", "content": {...}}` |
| `item/tool/call` | `{"contentItems": [], "success": false}`（未启用） |
| `applyPatchApproval` | `{"decision": "approved"|"approved_for_session"|"abort"|{"denied":{"rejection":"..."}}}` |
| `execCommandApproval` | 同上 |

- 未知 method：`blocking` 为真时抛 `UnsupportedServerRequest`；`jsonrpc.py` 捕获后回 `{"code": -32601, "message": ...}`。
- `jsonrpc.py` 新增 `JsonRpcServerError(code, message)`；`_handle_request` 捕获它并回对应 error；其他异常仍回 `-32000`。
- `codex.py` 的 `_on_server_request` 改为精确分派；删除 `"requestApproval" in method` 通配。
- 审批回调仍用现有 `active.approve`；`allow_session` → `acceptForSession` / `approved_for_session`；`deny` → `decline` / legacy denied。
- `item/tool/requestUserInput` / `mcpServer/elicitation` 没有 UI 回答通道时，回安全空答案/decline，并记录 warning；**不允许挂起**。

### C. Codex 状态/错误通知（P0）

- `serverRequest/resolved`：记录/清理该 request 的本地状态；至少不能抛错、不能影响后续 turn。
- `error`：记录 `willRetry` 和 `message`；如果 `active` 存在，存到 `active.last_error`；`turn/completed` failed 时优先用该 message。
- `turn/started`：如果 active 已存在，不重复建 turn。
- `thread/status/changed`：只记录，不改现有 UI 事件类型。
- 不要新增前端不认识的 event type；如果必须新增，先读 `src/stores/fleet.ts` 确认容错。

### D. OpenCode 权限（P0）

- `permission.asked` 分支：
  - `cmd_desc` 优先用 `data["permission"]`（v1）或 `data["action"]`（v2）；再拼 `patterns` / `resources`；不要只取 `title/type`。
  - 应答 body 改为 `{"reply": decision}`，删除 `{"decision": ...}`。
  - v1 路径 `/permission/{id}/reply`；v2 路径 `/api/session/{session_id}/permission/{id}/reply`。
  - 404 `PermissionNotFoundError`：不要重试，记录并结束该审批。
- 建议新增纯函数 `_permission_description(data) -> str` 和 `_permission_reply_path(prefix, session_id, perm_id) -> str`，方便单测。

### E. OpenCode 代际探测（P0）

- 新增 `_detect_generation(client) -> "1.x" | "2.x" | None`：
  1. `GET /api/info`（2s）：200 JSON 且有 `version` → `"2.x"`；404 → `"1.x"`；200 HTML → `None`。
  2. 回退 `GET /global/health`：200 JSON → `"1.x"`。
  3. 回退 `GET /api/health`：200 JSON → `"1.x"`（1.19.6 有 `/api/health` 但没有 `/api/info`）。
- `_detect_api_prefix` 继续保留，但 `probe()` 的 `version` 改成 `opencode-1.x` / `opencode-2.x`（或 `serve-1.x`），不要用 `serve-v2` 误导。
- `probe()` 的 capabilities 仍按现有逻辑；不要因探测失败抛异常。
- 测试：MockTransport 三组响应：`/api/info` 200 JSON、404、200 HTML；断言 generation/prefix。

### F. OpenCode 1.x question（P0）

- 在 v1 事件循环里新增 `question.asked`：
  - 解析 `properties.id`、`questions`。
  - emit 现有 `FormRequest` 形状（读 `opencode.py` 现有 v2 `form.created` 分支，复用字段）。
- `reply_form`：
  - generation 2.x：现有 `/api/session/{id}/form/{id}/reply`；取消用现有 delete（若 OpenAPI 没有 delete，则用 reject 端点，不要凭空造）。
  - generation 1.x：`POST /question/{form_id}/reply` body 由 answer 转换；取消 `POST /question/{form_id}/reject`。
  - 不支持时返回 `{"supported": false}`，不要返回假成功。
- 测试：MockTransport 断言 v1 走 `/question/...`、body 形状；v2 走 `/form/...`。

### G. OpenCode 写操作 JSON 守卫（P0）

- `rename_session` / `delete_session` / `reply_form` / `read_subscription_quota` 等写操作：成功必须有 JSON body 或 204；`200 text/html` 视为失败。
- 复用 `_is_json_response` / `_optional_json`；不要 `res.raise_for_status()` 后直接当成功。
- `delete_session` 目前吞异常；改为：404 视为已删除；HTML 200 抛 `UnsupportedProtocol` 或记录并返回。
- 测试：MockTransport 返回 `200 text/html`，断言 rename/delete 不报告成功。

### H. OpenCode 可测试性

- `OpenCodeAdapter.__init__` 新增可选 `transport: httpx.AsyncBaseTransport | None = None`；`_client()` 传入 `transport=self._transport`。
- 这是唯一允许的构造签名扩展；默认 `None` 保持现有行为。
- 测试用 `httpx.MockTransport`，不要起真实 server。

## 验收 gates

按顺序跑，全部通过才算完成：

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_codex_server_requests.py tests/test_opencode_protocol.py tests/test_contract_snapshots.py -q
.venv/bin/python -m pytest tests/ -q
```

- 若全量 `tests/` 有既有失败，先确认是否在 `main` 上同样失败；只修本次引入的回归，不要改无关测试。
- 测试不得依赖网络、真实 `codex`/`opencode`、loopback server。
- 不 commit；完成后保留工作区改动。

## 完成汇报格式

最后一条消息只写：

1. 改动文件清单（逐个）。
2. 三个 gate 的真实输出摘要（passed/failed 数量）。
3. 与 SPEC 不一致/未完成项（逐条，带文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留已完成改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
