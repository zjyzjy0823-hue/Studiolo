# 任务 S3 · Antigravity ACP：权限 / 提问 / todo / diff / 错误 + daemon 泛化

## 前置（已完成，别重做）

- S1 `6108ff5`：适配器核心（probe/握手/prompt/流式/取消/usage），`_on_acp_request` 目前是骨架
- S2：会话与模型/思考档位（合并后再开工时以最新 HEAD 为准）
- **不得回退**：probe 不初始化、握手不声明 `fs.writeTextFile`、128 KiB 保护、取消 → `cancelled`、set_model 用 resume 回读、effort 用回读值

## 必读

1. `docs/spec-antigravity-acp.md` 第 4.6.1、4.7、4.8、4.9 节
2. 现有 `adapters/antigravity.py`、`adapters/base.py` 的 `ApprovalCallback` 与 `reply_form` 契约
3. `adapters/hermes.py` 里 `request_approval` 的调用方式（同一 daemon 契约）
4. `daemon.py:1420`、`1469-1470`、`1563-1564`（**只改这四处 + 必要的 import，其他一律不动**）

## 本阶段范围

### 1. 权限与提问（spec 4.7）

`_on_acp_request(method, params)` 实现：
- `session/request_permission`：
  - `toolCall.toolCallId` 以 `interaction_` 开头 → 当**提问**处理：emit `FormRequest`（`formId = toolCallId`，`title = toolCall.title`，`fields = [{key:"choice", type:"string", options:[{value: optionId, label: option.name}]}]`）；`reply_form` 收到答案后回 `{"outcome":{"outcome":"selected","optionId":...}}`；用户取消回 `{"outcome":{"outcome":"cancelled"}}`；**永不自动放行**
  - 否则当工具审批：`command` 取 `toolCall.title`（execute 类优先 `rawInput.CommandLine`）；`risk`：`kind == "execute"` → `"high"`，其余 `"medium"`；决策映射 `allow_once → allow_once`、`allow_session → allow_always`（没有 `allow_always` 时退 `allow_once`）、`deny → reject_once`（没有则 `cancelled`）；若 `allow_always` 的 `_meta["agy.security.warning"]` 存在，把 warning 拼进 `command`/detail 供审批卡显示；超时 300s → deny
- `elicitation/create`：本阶段返回 `{"action":"decline"}`，不挂起
- `fs/read_text_file`：按 `allowed_roots` 校验后返回 `{"content": ...}`；越界返回 JSON-RPC error
- `fs/write_text_file`：一律拒绝（error），因为我们没声明写能力
- 未识别的 client 请求：返回 JSON-RPC error（**绝不静默丢弃**，否则 agy 会 0% CPU 死等）

### 2. `update_steps` → TodoUpdated（spec 4.6.1）

- 只处理 `title == "Run update_steps"` 且 `kind` 为空或 `other` 的 `tool_call`
- `rawInput.steps` 是数组 → emit `TodoUpdated`：`content = step.title`、`priority = "medium"`、`status = "completed" if step.status == "done" else (step.status or "pending")`
- 同一 `(sessionId, toolCallId)` 的后续 update 只维护集合，不重复 emit

### 3. 工具 diff（spec 4.6 表）

- `tool_call_update.content` 里 `type == "diff"` → 把 `newText`（或 patch 文本）放进 `ToolCallUpdate` 的 `detail`/`output`；复用 `acp_support.extract_diff_content`

### 4. 错误映射（spec 4.8）

统一用 `_AgyError(code, message)`，daemon 能拿到稳定 code：`agy_missing`、`agy_auth_required`（`-32000` / auth required）、`agy_version_unsupported`、`agy_prompt_too_large`、`agy_quota_exhausted`（`RESOURCE_EXHAUSTED`）、`agy_process_closed`、`agy_error`。若 daemon 现有映射会把自定义 code 吞掉，就在 adapter 内把 code 写进消息前缀并在交付里说明，**不要改 daemon 的错误翻译层**。

### 5. daemon 泛化（spec 4.9，唯一允许改的 daemon 位置）

| 行 | 现状 | 改成 |
|---|---|---|
| 1420 | `if not isinstance(adapter, HermesAdapter): raise ValueError(...)` | 用 `getattr(adapter, "set_session_effort", None)` + capabilities 含 `session-effort` 判断 |
| 1469-1470 | `**(adapter.session_effort_fields(sid) if isinstance(adapter, HermesAdapter) else {})` 等两行 | `getattr(adapter, "session_effort_fields", lambda _sid: {})(sid)` 同构 |
| 1563-1564 | 同上两行 | 同上 |

- `HermesAdapter`/`HermesWsAdapter` 的 `isinstance`（662、1052、2298、2320）**保持不动**
- 不把 Antigravity 加进任何 `isinstance` 元组

**测试**：扩展 `fake_agy_acp.py`（可配置发出一次 `request_permission`、一次 `interaction_` 提问、一次 `update_steps` 工具调用、一次带 diff 的 `tool_call_update`），新增 `tests/test_antigravity_acp_permissions.py`：
- allow_once / allow_session / deny 三种决策回传的 optionId 正确
- `interaction_` 永不自动放行；`reply_form` 能回 `selected`
- `fs/read_text_file` 越界被拒；`fs/write_text_file` 被拒
- 未识别请求返回 error（不挂起）
- `update_steps` → TodoUpdated 状态映射正确、不重复 emit
- diff 进入 detail/output
- daemon 的 `session.effort.set` 对 Antigravity 不再抛「不支持直接切换思考强度」

## 禁止

1. 不改 `daemon.py` 上述四行以外的逻辑；不改 `registry.py`、`backend/`、`src/`
2. 不做额度（S4）、不改前端
3. 不加依赖、不 commit、不改版本号

## 门禁

```bash
cd agent-node && .venv/bin/python -m pytest -q tests/test_antigravity_acp_permissions.py
cd agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet
```

基线：`1 failed, <S2 后总数> passed`；`test:fleet` 74 passed。失败集合必须不变。

## 交付格式

同 S1。
