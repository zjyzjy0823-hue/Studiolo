# 任务 S2 · Antigravity ACP：会话 + 模型/思考档位

## 前置（已完成，别重做）

S1 已提交 `6108ff5`：`adapters/antigravity.py`（541 行）、`adapters/acp_support.py`、`StdioJsonRpcProcess` 已支持 `env`、`tests/fixtures/fake_agy_acp.py`、`tests/test_antigravity_acp_core.py`（17 项，全绿）。**这四处的既有行为不得回退**：probe 不初始化、握手不声明 `fs.writeTextFile`、128 KiB 保护、取消映射 `cancelled`。

## 必读

1. `docs/spec-antigravity-acp.md` 第 4.4、4.5 节（会话与模型）
2. 现有 `adapters/antigravity.py`（S1 产物）与 `adapters/hermes_ws.py` 里模型/档位相关实现（同一 daemon 契约）
3. `agent-node/agent_node/daemon.py` 里 `models.list`、`session.model.set`、`session.effort.set`、`SessionHistory` 的调用位置（**只读**）

## 本阶段范围

**会话（spec 4.4）**
- `list_sessions(page, limit)`：`session/list` 分页；`cwd` 不在 `allowed_roots` 的过滤掉；返回 `{sessionId, provider:"antigravity", title, cwd, updatedAt}`
- `open_session(cwd, session_id=None, use_worktree=False)`：新会话 `session/new {cwd, mcpServers: []}`；已有会话 `session/load {sessionId, cwd, mcpServers: []}`（`session/load` 会重放历史）
- `get_history(session_id, limit)`：把 `session/load` 重放的 `user_message_chunk` / `agent_message_chunk` / `agent_thought_chunk` / `tool_call(_update)` 折叠成 Studiolo 历史消息（含工具调用与时长字段，结构对齐 `hermes.py` 的历史行形状）；未加载的会话先 `load`
- `rename_session` / `delete_session`：上游无原语 → 返回元数据/空操作，不报错
- 会话 ID 直接用 agy 的 `sessionId`，不生成映射

**模型与档位（spec 4.5）**
- `acp_support.py` 增加 `parse_model_state(session) -> {families, efforts, currentFamily, currentEffort}` 与 `split_tier(current, families, efforts)`；规则照 spec 4.5（最长前缀匹配 + `configOptions.currentValue` 兜底）
- `list_models()`：返回 `[{id: family, label, provider:"antigravity", efforts, defaultEffort}]`
- `set_session_model(model_id)`：带档位 id（`gemini-4-neon-high`）先拆成 family+effort；`session/set_model {sessionId, modelId: family}`；返回 `{}` 时用 `session/resume` 回读确认；返回 `{"currentModel": family}`
- `set_session_effort(effort)`：`session/set_config_option {sessionId, configId:"thought_level", value: effort}` → 回读 `thought_level.currentValue` → 返回 `{"currentEffort": <回读值>}`
- `session_model_fields(session_id)` / `session_effort_fields(session_id)`：供 daemon 在 `SessionHistory` / subscribe / `ContextUsage` 里回显

**重要实测事实（必须遵守）**
- `session/set_model` 返回 `{}` 但**生效**，所以必须用 `session/resume` 回读，不能以返回体判断成功
- 本机实测 `thought_level=xhigh` 回读为 `high`（当前模型上限）→ **返回与 UI 回显一律用回读值**，不允许把用户请求值当成生效值

**测试**：扩展 `fake_agy_acp.py`（增加 `session/list`、`session/load` 重放、`session/resume`、`set_model`/`set_config_option` 状态保持、`thought_level` 上限钳制），新增 `tests/test_antigravity_acp_sessions.py` 覆盖
- 模型解析：families/efforts/current 正确；带档位 id 拆分正确
- `set_session_model`：发送 `session/set_model`，空返回后 `resume` 回读；非法 family 报错
- `set_session_effort`：发送 `set_config_option`，回读为钳制后的值
- `open_session`：新会话 → `session/new`；已有 → `session/load` 并拿到历史
- `list_sessions`：`allowed_roots` 外的 cwd 被过滤
- `get_history`：文本 + 工具调用折叠形状正确

## 禁止

1. 不改 `daemon.py`、`registry.py`、`backend/`、`src/`
2. 不做权限/审批/表单/todo（S3）、不做额度（S4）
3. 不加依赖、不 commit、不改版本号
4. 不回退 S1 已有行为与测试

## 门禁

```bash
cd agent-node && .venv/bin/python -m pytest -q tests/test_antigravity_acp_core.py tests/test_antigravity_acp_sessions.py
cd agent-node && .venv/bin/python -m pytest -q
```

基线：`1 failed, 498 passed`（既有 `alembic` 失败）。结束后失败集合必须不变。

## 交付格式

同 S1：改动文件（`文件:行`）、门禁真实输出、与 SPEC 不一致处、中断时的续跑点。
