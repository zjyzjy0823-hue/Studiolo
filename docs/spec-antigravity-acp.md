# 规格：Antigravity（agy）ACP 适配器

> 状态：待实现
> 实施者：Codex / agy
> 验证者：riri
> 日期：2026-11-28
> 关联分析：`~/Projects/refs/studiolo-antigravity-adapter-analysis.md`

---

## 0. 一句话

把 `agent-node` 里的 Antigravity 占位适配器替换成 **ACP 适配器**：spawn 官方 `agy acp`，用 JSON-RPC 驱动，复用 Studiolo 已有的 `StdioJsonRpcProcess` 与事件/审批模型。核心能力（流式、工具、diff、逐工具审批、模型/思考档位、会话列表与恢复、取消、token/上下文统计）全支持；cron、MCP 列表、checkpoint/git 等外围能力明确不支持。

---

## 1. 现状与问题

| 项 | 现状 |
|---|---|
| 适配器 | `agent-node/agent_node/adapters/antigravity.py` 只有 48 行，继承 `SubprocessCliAdapter` |
| 实际命令 | `args_template=("run",)` + prompt → `agy run "<text>"` |
| 实测 | `agy run "hi"` → `Error: unexpected argument "run".`（rc=2），**完全不可用** |
| probe | 只看 `agy --version`，二进制在就返回 `ready`；UI 看着可用，一发就失败 |
| 能力 | 无模型选择、无思考档位、无逐工具审批、无会话恢复、无结构化 tool_call |
| 测试 | 只覆盖「二进制不存在 → unavailable」（`tests/test_adapters_and_transfer.py:1260`） |
| 架构文档 | `docs/architecture-plan-v0.6.2.md:68` 原计划包 `google-antigravity` Python SDK；但 SDK 只支持 GEMINI_API_KEY / Vertex，**吃不到 Antigravity 订阅** |

**结论：当前 provider 是占位状态，必须整体替换，不要在旧 stub 上修补。**

---

## 2. 目标 / 非目标

### 2.1 目标（v1）

- 在 Studiolo Fleet Chat 里选择 Antigravity，能正常聊天、流式输出思考与正文。
- 工具调用可见：read / edit / execute / search 等，带 `kind`、`locations`、`input`、`output`、`status`。
- 编辑类工具能把 agy 返回的 `diff` 内容展示出来（至少作为工具详情/输出）。
- 每次工具执行前弹 Studiolo 审批卡；支持「允许一次 / 本会话允许 / 拒绝」。
- 模型选择器显示 agy 的模型家族；思考档位显示 low/medium/high/xhigh。
- 会话：新建、列表、恢复；恢复时能拿到 agy 历史。
- 停止按钮：`session/cancel`，状态正确显示 cancelled。
- token / 上下文统计：turn 级 TokenUsage + 实时 ContextUsage。
- （v1.1）主页 `SubscriptionQuotaPanel` 显示 Antigravity 的 Gemini / Claude+GPT 两组额度。
- 失败可诊断：未安装、未登录、版本过低、额度耗尽、prompt 过大、进程崩溃。

### 2.2 非目标（v1 不做，写进 UI 的 unsupported）

- Cron / 定时任务（agy 只有 `/schedule` 命令，不接）。
- MCP 服务列表、rules/skills 面板（ACP 不提供；要另做 CLI/文件扫描）。
- Checkpoint / Git commit / diff snapshot 的完整文件同步（v1 只展示工具 diff）。
- Artifact、子 agent 卡片、swarm 编排。
- 会话重命名/删除（agy ACP 只有 `session/close`）。
- 多账号自动轮换（政策红线）。
- 下载/分发 agy 二进制（v1 只检测本机安装；托管 runtime 留给后续）。
- 读取/复制 OAuth token、反向代理、OpenAI 兼容桥（政策红线）。
- 图片/音频多模态附件（v1 只把附件当文本路径传入；v1.1 再做 ACP image blocks）。

---

## 3. 协议事实（本机实测，agy 1.5.18/19）

| 能力 | 结果 |
|---|---|
| `initialize` | `agentInfo: {name:'Antigravity ACP Server', version:'1.5.19'}`；`loadSession:true`；`sessionCapabilities: resume/list/close/load/additionalDirectories`；authMethods: oauth-personal / oauth-business / gemini-api-key / agent-platform |
| `session/new` | 27 个 `availableModels`；11 个 `configOptions`；4 种 mode |
| 模型结构 | `configOptions.model.options` = 家族（`gemini-4-neon`…）；`availableModels` = 带档位 id（`gemini-4-neon-high`） |
| 思考档位 | `configOptions.thought_level`，值 `low/medium/high/xhigh` |
| 模型切换 | `session/set_model {modelId: family}` 返回 `{}` 但生效；`session/set_config_option(model, family)` 也生效 |
| 会话列表 | `session/list` → `{sessionId, cwd, title, updatedAt}` |
| 会话恢复 | `session/resume {sessionId, cwd}` 返回 models/configOptions/modes，**不重放**；`session/load` 会重放 user/assistant |
| 流式 | `agent_message_chunk` / `agent_thought_chunk` |
| 工具 | `tool_call` / `tool_call_update`；`name=run_command/read_file/write_file`；`kind=execute/read/edit`；`locations`；`rawInput`；`rawOutput` |
| 工具 diff | 写文件完成时 `tool_call_update.content = [{type:'diff', path, newText}]` |
| 审批 | `session/request_permission`；`run_command` 常见选项 `allow_once`/`reject_once`；部分工具带 `allow_always` + `agy.security.warning` |
| 提问 | `elicitation/create`（表单）和 `interaction_` 前缀的 permission（选项式提问） |
| 取消 | `session/cancel` → prompt 返回 `stopReason:'cancelled'` |
| 上下文 | `usage_update {used, size}`；`gemini-4-neon` size=1,048,576 |
| token | `usage {inputTokens, outputTokens, cachedReadTokens, cachedWriteTokens, thoughtTokens, totalTokens}`；`total = input + cachedRead + output`（thought 不计入 total 的公式） |
| 命令 | `available_commands_update` 返回 `/goal`、`/compact`、`/schedule`、`/browser`、`/plan`、`/grill-me` 等 |
| 网关 | **不需要** `:8877`；直接 spawn 官方二进制即可 |

版本门（来自 T3/Orca 的生产实践）：
- **1.5.1+**：模型对所有 ACP 客户端开放（`OPEN_MODEL_ACCESS_RELEASE`）；
- **1.5.0+**：运行中收到的下一个 prompt 被当作 steer；
- **1.5.5+**：Orca 的宿主 ACP 最低版本；
- 推荐 **1.5.12+**（T3 文档）。

---

## 4. 设计

### 4.1 模块与文件

| 文件 | 动作 |
|---|---|
| `agent-node/agent_node/adapters/antigravity.py` | **整体替换**为 `AntigravityAdapter(AgentAdapter)` |
| `agent-node/agent_node/adapters/acp_support.py` | 新增：纯函数（版本比较、模型解析、usage 归一、tool 归一、permission 选择、update_steps→plan） |
| `agent-node/agent_node/daemon.py` | 去掉 3 处 `isinstance(adapter, HermesAdapter)` 的硬编码，改成能力/duck-typing |
| `agent-node/agent_node/adapters/registry.py` | 传 `args/env/geminiDir/appDataDir/clientInfo/dangerouslySkipPermissions` |
| `agent-node/config.example.json` | 补 antigravity 配置示例 |
| `src/components/chat/providerMeta.ts` | `shortDesc` 改为 `Antigravity ACP (agy)` |
| `src/types/fleet.ts` | `SubscriptionQuotaProvider` 增加 `'antigravity'` |
| `src/components/ui/SubscriptionQuotaPanel.vue` | provider 列表/状态文案增加 Antigravity |
| `backend/app/fleet/routes.py` | subscription-quota 的 provider Literal 增加 `antigravity` |
| `agent-node/tests/fixtures/fake_agy_acp.py` | 新增假 ACP server |
| `agent-node/tests/test_antigravity_acp.py` | 新增测试 |
| `docs/spec-antigravity-acp.md` | 本文件 |

不新增依赖（只用 stdlib + 现有 `asyncio`）。

### 4.2 配置

`agent-node/config.example.json`：

```json
"antigravity": {
  "enabled": true,
  "command": "agy",
  "args": [],
  "geminiDir": "",
  "appDataDir": "",
  "clientInfo": { "name": "studiolo", "version": "0.9.14" },
  "dangerouslySkipPermissions": false,
  "minVersion": "1.5.1",
  "quotaCommand": "",
  "env": {}
}
```

规则：
- `command` 为空时用 `agy`；支持绝对路径。
- `quotaCommand` 为空时用 `command`；`read_subscription_quota()` 用它跑 `-p=/quota`（见 4.11）。
- `args` 追加在 `acp` 之后（例如 `["--disable-telemetry"]`）。
- `geminiDir` 非空 → 加 `--gemini-dir <path>`；`appDataDir` 同理 `--app-data-dir`。
- `clientInfo` 默认 `{name:"studiolo", version:"0.9.14"}`；允许覆盖（调试用）。
- `dangerouslySkipPermissions=true` → 加 `--dangerously-skip-permissions`；**只有用户显式选择「完全放行」时才允许**。
- `env` 覆盖子进程环境（代理等）；默认继承父进程。
- `minVersion` 默认 `1.5.1`；低于该版本 probe 返回 `error`。

### 4.3 进程与 probe

**`probe()`**
1. `shutil.which(command)`（或绝对路径存在）→ 否则 `unavailable`。
2. 跑 `agy --version`，环境加 `AGY_CLI_DISABLE_AUTO_UPDATE=1`，超时 4s；版本字符串取首行。
3. 跑 `agy acp --help`，检查输出含 `acp`；失败 → `unavailable`。
4. 版本 < `minVersion` → `AdapterProbe(status="error", version=...)`，capabilities 照给。
5. capabilities：
   `("chat","history","approval","worktree","models","session-model","session-effort","context-usage")`
6. **不要**在 probe 里 `initialize`/`session/new`（会读 keyring、起 MCP/hooks）；深度探测留给首次 prompt。

**`_ensure_acp()`**
- 命令：`[command, "acp", *args, *(--gemini-dir ...), *(--app-data-dir ...), *(--dangerously-skip-permissions)]`
- 环境：父进程 + `AGY_CLI_DISABLE_AUTO_UPDATE=1` + `env` 覆盖。
- 使用 `StdioJsonRpcProcess(..., cwd=allowed_roots[0], on_notification=self._on_acp_update, on_request=self._on_acp_request, auto_start=False)`。
- `initialize` 参数：

```python
{
  "protocolVersion": 1,
  "clientCapabilities": {
    "fs": {"readTextFile": True, "writeTextFile": False},
    "terminal": False,
  },
  "clientInfo": {"name": "studiolo", "version": "0.9.14"},
}
```

**不要** advertise `writeTextFile`：T3 注释明确，声明写能力会让 agy 把 diff 编辑换成整文件 `client_edit_file`，丢失 diff。

- 初始化后校验：
  - `agentInfo.name` 包含 `Antigravity`；
  - `agentInfo.version` 解析后 ≥ `minVersion`；
  - `sessionCapabilities` 含 `resume`/`list`/`load`（缺哪个就降级）。
- 进程死掉：`_ensure_acp` 检测 `is_alive()`，`stop()` 后重建，并清空 `_loaded_sessions`；恢复会话用 `session/resume`。

### 4.4 会话

| 方法 | 行为 |
|---|---|
| `list_sessions(page, limit)` | `session/list {cursor?}` 分页；每行映射 `{sessionId, provider:'antigravity', title, cwd, updatedAt}`；cwd 不在 `allowed_roots` 的置空/过滤 |
| `open_session(cwd, session_id=None, use_worktree=False)` | `prepare_session_dir` 校验/建 worktree；新会话 → `session/new {cwd, mcpServers: []}`；已有会话 → `session/load {sessionId, cwd, mcpServers: []}`（Studiolo 需要历史重放） |
| `get_history(session_id, limit)` | 若 `_loaded_sessions` 不含该会话 → `session/load` 重放；把 `user_message_chunk` / `agent_message_chunk` / `agent_thought_chunk` / `tool_call(_update)` 折叠成 Studiolo 历史消息；返回最近 limit |
| `rename_session` / `delete_session` | 无 ACP 原语；返回元数据/空操作，UI 标注「上游不支持」 |
| 恢复读状态 | `session/resume {sessionId, cwd}`（不重放）用于 `set_session_model/effort` 后回读、`list_models` 预热 |

会话 ID 直接用 agy 的 `sessionId`（UUID），Studiolo 不再生成映射。

### 4.5 模型与思考档位

解析（`acp_support.py`）：

```python
def parse_model_state(session: dict) -> dict:
    opts = {o["id"]: o for o in session.get("configOptions", [])
            if isinstance(o, dict) and o.get("type") == "select"}
    model_opt = opts.get("model")
    thought_opt = opts.get("thought_level")

    families = [
        {"id": o["value"], "label": o.get("name") or o["value"]}
        for o in (model_opt or {}).get("options", [])
        if isinstance(o, dict) and o.get("value")
    ]
    efforts = [
        str(o["value"]).lower()
        for o in (thought_opt or {}).get("options", [])
        if isinstance(o, dict) and o.get("value")
    ]

    current_model_id = (session.get("models") or {}).get("currentModelId") or ""
    current_family, current_effort = split_tier(current_model_id, families, efforts)
    if not current_family and model_opt:
        current_family = str(model_opt.get("currentValue") or "") or None
    if not current_effort and thought_opt:
        current_effort = str(thought_opt.get("currentValue") or "") or None
    return {"families": families, "efforts": efforts,
            "currentFamily": current_family, "currentEffort": current_effort}
```

`split_tier` 规则：
- 在 families 里找最长的 `family`，使 `current == family` 或 `current.startswith(family + "-")`；
- 后缀在 efforts 里则作为 `currentEffort`；
- 找不到就返回 `(None, None)`，由 `configOptions.currentValue` 兜底。

`list_models()` 返回 `FleetModel[]`：

```python
[{"id": f["id"], "label": f["label"], "provider": "antigravity",
  "efforts": efforts, "defaultEffort": current_effort if f["id"] == current_family else None}]
```

**`set_session_model(model_id)`**
1. 若 `model_id` 是带档位 id（如 `gemini-4-neon-high`），拆成 family + effort；
2. 校验 family 在 `families` 里，否则报错「该账号不可用」；
3. `session/set_model {sessionId, modelId: family}`；
4. 返回 `{}` 时用 `session/resume` 回读 `currentValue`；确认后再更新 `_model_by_session`；
5. 返回 `{"currentModel": family}`。

**`set_session_effort(effort)`**
1. 校验 `effort` 在 `efforts` 里；
2. `session/set_config_option {sessionId, configId:'thought_level', value: effort}`；
3. 回读 `thought_level.currentValue`；更新 `_effort_by_session`；
4. 返回 `{"currentEffort": effort}`。

**`session_model_fields` / `session_effort_fields`**：供 daemon 在 `SessionHistory` / `session.subscribe` / `ContextUsage` 里回显，必须实现。

### 4.6 提示与事件映射

`send_prompt` 流程：

1. 校验会话存在、无并发 turn；
2. `prompt_text = merge_prompt_with_attachments(text, attachments)`；
3. 如果 `options.model` / `options.effort` 有值，先 `set_session_model/effort`；
4. **prompt 大小保护**：`len(prompt_text.encode('utf-8')) > 128*1024` → 直接抛 `ValueError("agy_prompt_too_large")`，不发送；
5. emit `Accepted`（含 `sessionId/runId/requestId/provider/currentModel/currentEffort`）；
6. `session/prompt {sessionId, prompt:[{type:'text', text: prompt_text}]}`，`timeout=None`；
7. 结果：
   - `usage` → 归一后 `TokenUsage(scope='turn', source='exact')`；
   - `stopReason in ('cancelled','canceled')` → `Failed(code='cancelled')`；
   - 其他 → `Completed`；
8. finally：清 `_turns` / `_approvals` / `_tool_starts`。

事件映射：

| ACP 通知 | Studiolo 事件 | 说明 |
|---|---|---|
| `agent_message_chunk` | `TextDelta` | `content.text` |
| `agent_thought_chunk` | `ThoughtDelta` | `content.text` |
| `tool_call` | `ToolCall` + `ToolCallUpdate(running)` | 记录 `callId/name/title/kind/rawInput` |
| `tool_call_update` | `ToolCallUpdate` | status: `in_progress/pending`→`running`；`completed`→`completed`；`failed/error`→`error`；`output` 取 `rawOutput`/`content` 文本 |
| `tool_call_update.content[{type:'diff'}]` | `ToolCallUpdate` 的 `detail`/`output` | v1 把 `newText` 或 patch 文本放进 `detail`；完整 DiffSnapshot 留 v1.1 |
| `update_steps` 工具调用 | `TodoUpdated` | 见 4.6.1 |
| `plan`（若未来出现） | `TodoUpdated` | entries → items |
| `usage_update` | `ContextUsage` | `{used, size}`；`capacityTokens=size` |
| `available_commands_update` | 忽略（v1） | v1.1 可做命令菜单 |
| `session_info_update` | 忽略（v1） | 标题变化不强制同步 |
| `config_option_update` | 更新 `_model_by_session` / `_effort_by_session` | 可选 |

#### 4.6.1 `update_steps` → TodoUpdated

agy 把步骤清单作为 tool_call 发：

```json
{
  "sessionUpdate": "tool_call",
  "toolCallId": "call_x",
  "title": "Run update_steps",
  "kind": "other",
  "rawInput": {"steps": [
    {"title": "检查仓库状态", "status": "done"},
    {"title": "跑测试", "status": "in_progress"}
  ]}
}
```

规则（对齐 T3 `makeAntigravityUpdateStepsPlans`）：
- 只处理 `title == "Run update_steps"` 且 `kind` 为空或 `other` 的调用；
- 按 `(sessionId, toolCallId)` 记住该调用；
- 只要 `rawInput.steps` 是数组，就转成 `plan.entries`：
  `content=step.title`，`priority='medium'`，`status = 'completed' if step.status=='done' else step.status or 'pending'`；
- 该调用的后续 update 只用来维护 calls 集合；不重复 emit；
- 其他工具的 update 不转换。

#### 4.6.2 usage 归一

```python
input_total = usage["inputTokens"] + usage.get("cachedReadTokens", 0)
cached      = usage.get("cachedReadTokens", 0)
reasoning   = usage.get("thoughtTokens", 0)
total       = usage.get("totalTokens") or (input_total + usage["outputTokens"])
```

不要把 `extract_usage_counts` 直接套在 agy usage 上（它不认识 `cachedReadTokens` / `thoughtTokens`）。

### 4.7 权限与提问

`_on_acp_request(method, params)`：

**`session/request_permission`**

- 若 `toolCall.toolCallId` 以 `interaction_` 开头 → 这是**提问**，不是审批：
  - emit `FormRequest`：`formId = toolCallId`，`title = toolCall.title`，`fields = [{key:'choice', type:'string', options:[{value:optionId,label:option.name}]}]`；
  - `reply_form` 收到答案后，对原始 permission 请求返回 `{"outcome":{"outcome":"selected","optionId":...}}`；
  - 如果用户取消 → `{"outcome":{"outcome":"cancelled"}}`；
  - **永不自动放行**（即使 autoApprove）。
- 否则是工具审批：
  - `command` 传给 `request_approval` 的字符串：`toolCall.title` 或 `rawInput.CommandLine`（execute 用命令，其他用 title）；
  - `risk`：`execute` → `"high"`，其他 → `"medium"`（v1 保守）；
  - 决策映射：
    - `allow_once` → 找 `kind == 'allow_once'` 的 optionId；
    - `allow_session` → 找 `kind == 'allow_always'`；没有就退 `allow_once`（并让 daemon 记住命令，见下）；
    - `deny` → 找 `kind == 'reject_once'`；没有就返回 `{"outcome":{"outcome":"cancelled"}}`；
  - 如果 `allow_always` 带 `_meta['agy.security.warning']`，把 warning 文本拼进 `command` 或 `detail`，让审批卡显示风险提示；
  - 用户超时（daemon 300s）→ `deny`。

**`elicitation/create`**（v1.1，可选）
- 解析 `{mode:'form', message, fields}`；
- 转 `FormRequest`；`reply_form` 把答案转成 elicitation 响应；
- v1 可以先返回 `{"action":"decline"}`，并在 UI 标注「该问题类型暂不支持」。

**`fs/read_text_file` / `fs/write_text_file`**
- v1 只声明 `readTextFile: true`，不声明 write；
- 如果 agy 发 `fs/read_text_file`，按 `allowed_roots` 校验后返回内容；越界 → JSON-RPC error；
- 如果发 `fs/write_text_file`，一律拒绝（因为我们没声明写能力）。

### 4.8 错误映射

| 现象 | 映射 |
|---|---|
| 二进制缺失 | `probe=unavailable`；prompt 前返回 `Failed(code='agy_missing')` |
| 未登录 / `-32000` auth required | `Failed(code='agy_auth_required', message='请先在终端运行 agy acp --login')` |
| 版本 < minVersion | `probe=error`；prompt 前 `Failed(code='agy_version_unsupported')` |
| prompt > 128 KiB | 不发请求，`Failed(code='agy_prompt_too_large')` |
| `RESOURCE_EXHAUSTED` / quota 文案 | `Failed(code='agy_quota_exhausted')`；不要重试 |
| JSON-RPC 进程关闭 | `Failed(code='agy_process_closed')`；下次 prompt 重建进程 |
| 其他 RPC error | `Failed(code='agy_error', message=str(err))` |

### 4.9 daemon 泛化（必须改）

当前 daemon 有 3 处对 `HermesAdapter` 的硬编码，Antigravity 会被误伤：

| 位置 | 现状 | 改成 |
|---|---|---|
| `daemon.py:1324` | `if not isinstance(adapter, HermesAdapter): raise ValueError("当前适配器不支持直接切换思考强度")` | `set_effort = getattr(adapter, "set_session_effort", None); if set_effort is None: raise ...`，并校验 `session-effort` 能力 |
| `daemon.py:1371-1372` | `adapter.session_effort_fields(sid) if isinstance(adapter, HermesAdapter) else {}` | `getattr(adapter, "session_effort_fields", lambda _sid: {})(sid)` |
| `daemon.py:1444-1445` | 同上（`SessionHistory`） | 同上 |

其他 `isinstance(adapter, HermesWsAdapter)` 是 Hermes gateway 专属（媒体/外部队列），保持不动。

同时：
- `AgentAdapter` 基类可以加一个可选 `async def set_session_effort(...)` 默认抛 `NotImplementedError`，或继续 duck-typing；二选一，**不要**把 Antigravity 加进 `isinstance` 元组。
- `session.effort.set` 的 UI 门是 `capabilities.includes('session-effort')`；adapter 的 `probe.capabilities` 必须包含它。
- `models.list` / `session.model.set` 已经是泛型，无需改。

### 4.10 前端

- `src/components/chat/providerMeta.ts:18`：`shortDesc` 改为 `Antigravity ACP (agy)`。
- 模型选择器已支持 `efforts` 数组；adapter 必须返回非空 `efforts`，否则档位菜单不出现。
- 当前模型/档位通过 `ContextUsage` 帧回显（`currentModel` / `currentEffort`），daemon 改动后生效。
- 未安装/版本过低：`FleetNodesSection` 已显示 adapter status/capabilities；不需要新页面。可选加一行安装提示，链接 `https://antigravity.google/docs/cli/install`。

### 4.11 主页额度显示（v1.1）

**结论先说：额度不能从 ACP 拿。** `agy acp` 的 `session/prompt` 里发 `/quota` 会被当成普通文本（实测：模型回复「命令未识别」，还白烧了一次 token）；ACP 也没有 quota 方法。唯一稳定的官方入口是 **print 模式**：

```bash
agy -p=/quota --output-format json
```

实测返回（已脱敏）：

```json
{
  "status": "SUCCESS",
  "command": {
    "name": "usage",
    "data": {
      "groups": [
        {"name": "Gemini Models", "buckets": [
          {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8377, "reset_time": "2026-12-03T07:58:43Z"},
          {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9861, "reset_time": "2026-11-28T14:36:37Z"}
        ]},
        {"name": "Claude and GPT models", "buckets": [
          {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.4880, "reset_time": "2026-12-03T02:49:11Z"},
          {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"}
        ]}
      ]
    }
  }
}
```

#### 适配器实现

`AntigravityAdapter.read_subscription_quota()`：

1. 命令：`[quotaCommand or command, "-p=/quota", "--output-format", "json"]`
2. 环境：`AGY_CLI_DISABLE_AUTO_UPDATE=1` + 配置的 `env`；**不要**设置 `CLOUD_CODE_URL`（除非用户自己的 wrapper 这么做）。
3. 超时 15s；超时/非零退出/无法解析 → `{"status":"unavailable","checkedAt":null,"windows":[]}`。
4. 取 stdout 最后一个可解析的 JSON 行；`status != "SUCCESS"` → `no_data`。
5. 解析 `command.data.groups[].buckets[]`：

| agy 字段 | Studiolo `SubscriptionQuotaWindow` |
|---|---|
| `group.name` | `group` |
| `window: "5h"` | `kind: "primary"`，`windowMinutes: 300` |
| `window: "weekly"` | `kind: "secondary"`，`windowMinutes: 10080` |
| `window: "monthly"` | `kind: "monthly"`，`windowMinutes: null` |
| `remaining_fraction * 100` | `remainingPercent`（clamp 0–100，保留 1 位小数） |
| `reset_time` RFC3339 | `resetsAt` epoch 秒；`1970-01-01T00:00:00Z` → `null` |

6. 最多 16 个 window（后端 schema 限制）；没有有效 bucket → `no_data`。
7. 60 秒内存缓存（参考 Codex 的 `_quota_cache`），手动刷新时清缓存。
8. `probe.capabilities` 增加 `subscription-quota`，否则后端直接返回 `unsupported`。

#### 前端/后端改动

| 文件 | 改动 |
|---|---|
| `src/types/fleet.ts:31` | `SubscriptionQuotaProvider = 'codex' \| 'opencode' \| 'antigravity'` |
| `src/components/ui/SubscriptionQuotaPanel.vue:12` | providers 增加 `{ id: 'antigravity', label: 'Antigravity' }`；状态文案加分支 |
| `backend/app/fleet/routes.py:205` | `provider: Literal["codex","opencode","antigravity"]` |
| 面板状态 | `no_data` → 「Antigravity 未返回额度」；`unavailable` → 「读取失败，请检查 agy 或地区限制」；`unsupported` → 「当前 Agent Node 版本暂不支持」 |

#### 重要限制：地区锁与 `:8877`

- 在 **正常账号** 上，`agy -p=/quota` 不需要网关，直接可用。
- 在 JY 这台机器上，print 模式被地区资格判定拦住；只有走 `~/.local/bin/agyq`（即 `:8877` 网关）才能拿到额度。产品默认用 `agy`，所以他的主页会显示 **`unavailable`**；如果想让本机看到额度，只能在 node 配置里把 `quotaCommand` 指向 `agyq`——**这是个人本机 override，不能写进产品默认逻辑**。
- 不建议为了额度显示保留 `:8877`：剥 `ineligibleTiers` 是 Google 通用 ToS 的 "bypassing protective measures"，风险比「接 ACP」本身更高（见第 8 节）。额度卡片显示不了，比账号风险小。

### 4.12 生命周期

- `close()`：`proc.stop()`；daemon 退出时调用。
- 进程崩溃：下一次 `_ensure_acp` 重建；已加载会话用 `session/resume` 恢复。
- 不自动重启 `agy` 的更新；`AGY_CLI_DISABLE_AUTO_UPDATE=1` 固定。
- 不设置 `CLOUD_CODE_URL`（不要依赖本机 `:8877` 网关）。

---

## 5. 测试

### 5.1 假 ACP server

新增 `agent-node/tests/fixtures/fake_agy_acp.py`：
- 读 stdin 的 NDJSON JSON-RPC；
- `initialize` → `agentInfo {name:'Antigravity ACP Server', version:'1.5.18'}`, `sessionCapabilities {resume, list, load}`；
- `session/new` → 固定 sessionId + 2 个 families + 4 个 efforts + modes；
- `session/prompt` → 发 `agent_message_chunk`、`tool_call`（execute）、`session/request_permission`、`usage_update`，然后返回 `{stopReason:'end_turn', usage:{...}}`；
- `session/resume` → 返回状态、不重放；
- `session/load` → 重放 user/assistant；
- `session/list` → 两行；
- `session/set_model` / `session/set_config_option` → 返回 `{}` 并更新内部 current；
- `session/cancel` → 让 prompt 返回 `cancelled`。

### 5.2 单元/集成用例

- [ ] probe：缺失 → unavailable；`agy acp --help` 不含 acp → unavailable；版本 1.4.9 → error；1.5.18 → ready + capabilities
- [ ] 模型解析：families/efforts/current 正确；带档位 id 拆分正确
- [ ] `set_session_model`：发 `session/set_model`，空结果后 `session/resume` 回读
- [ ] `set_session_effort`：发 `session/set_config_option(thought_level)`
- [ ] `open_session` 新会话 → `session/new`；已有 → `session/load` 并拿到历史
- [ ] `session/list` 过滤 `allowed_roots`
- [ ] `send_prompt`：TextDelta / ThoughtDelta / ToolCall / ToolCallUpdate / TokenUsage / ContextUsage / Completed
- [ ] `update_steps` → TodoUpdated
- [ ] 工具 diff → ToolCallUpdate 的 detail/output 含 diff
- [ ] 权限：allow_once / allow_session（有 allow_always 时）/ deny；`interaction_` 不自动放行
- [ ] 取消：`session/cancel` → `Failed(cancelled)`
- [ ] usage 归一：input+cached+output = total
- [ ] quota 解析：样例 JSON → Gemini 2 + Claude/GPT 2 个 window；`5h`→primary/300、`weekly`→secondary/10080；1970 reset→null；坏 JSON→unavailable
- [ ] prompt 128 KiB 保护
- [ ] daemon：Antigravity 的 `session.effort.set` 不再被 `isinstance` 拒绝
- [ ] 回归：Hermes 现有测试全绿

### 5.3 真机冒烟（JY 的 Mac mini）

- [ ] Studiolo → Fleet → Antigravity → 新建会话 → 「回复 pong」有流式回复
- [ ] 模型选择器显示家族与档位；切 `gemini-3.8-flash` + `high` 生效
- [ ] 让它跑 `ls` → 审批卡 → 允许 → 输出；拒绝 → 工具 failed
- [ ] 让它写一个文件 → 工具卡片显示 diff
- [ ] 长回复中点停止 → `cancelled`
- [ ] 重启 agent-node → 会话列表可见、恢复历史
- [ ] 上下文占用显示 `used/size`
- [ ] 不启动 `:8877` 网关也能工作

---

## 6. 验收标准

1. `npx vue-tsc --noEmit` 0；`npm run test` / agent-node 测试全绿。
2. 新增 `test_antigravity_acp` 全绿；Hermes 适配器测试不回归。
3. 真机冒烟 8 项全过。
4. `probe` 在未安装/版本过低时不再显示 `ready`。
5. 事件流中不再出现「Antigravity 发消息就报 `unexpected argument run`」。

---

## 7. 分阶段

| 阶段 | 内容 | 估时 |
|---|---|---|
| P1 | `acp_support` + `AntigravityAdapter` 核心（握手/new/prompt/流式/取消/usage） | 2–3 天 |
| P2 | 模型/档位（解析、set_model、thought_level、回读） | 1 天 |
| P3 | 会话（list/load/resume/history/cwd 过滤） | 1–2 天 |
| P4 | 权限（allow_once/allow_session/deny、interaction_ 提问） | 1 天 |
| P5 | 外围（update_steps→Todo、diff detail、版本/错误 UX） | 1 天 |
| P6 | 测试 fixture + daemon 泛化 + 真机验收 | 1–2 天 |

总计约 **7–10 人日**。P1+P2 是最小可用；P3/P4 不要省，否则会话和审批不完整。

---

## 8. 风险与政策

| 风险 | 缓解 |
|---|---|
| agy ACP 版本变化 | 版本门 + initialize 能力协商 + 假 fixture + 真机冒烟；不要写死模型 id |
| 模型家族/档位语义变化 | 每次从 `configOptions` 读，不缓存写死 |
| 单进程多会话并发 | v1 每会话串行；P1 里测两个 session 并发；必要时每会话一个进程 |
| prompt 过大 | 128 KiB 保护 + 明确报错 |
| 权限选项没有 allow_always | 退 allow_once；daemon 的 `_session_allowed_commands` 按命令记忆 |
| agy 自更新 | `AGY_CLI_DISABLE_AUTO_UPDATE=1` |
| 额度读取依赖 print 模式 | ACP 没有 quota 方法；`agy -p=/quota` 在地区锁账号上需要网关。产品默认 `agy`，失败显示 `unavailable`；不要把 `:8877` 写进产品逻辑 |
| 未登录/地区限制 | 错误分类 + 提示 `agy acp --login`；**不要**把 `:8877` 网关写进产品 |
| 政策灰区 | UI 披露「使用你自己的 Antigravity 登录；官方 FAQ 不承诺第三方 application 包装」；不做账号轮换/token 复用 |
| 二进制不分发 | v1 只检测本机 `agy`；托管 runtime 留后续（参考 T3 的 sha256/版本清单） |

**政策原文（必须保留在 README/设置页的说明里）：**
- Terms §6："Using third party software, tools, or services to access the Service (e.g. using OpenClaw with Antigravity OAuth) is a breach of this Agreement."
- FAQ："Wrapping `agy` inside third-party coding agents or applications, or automating account rotation, is not supported under consumer plans."

Studiolo 的做法是「驱动官方 CLI、不碰 token」，不属于 §6 的 token 复用；但仍落在 FAQ 的 `not supported` 灰区，产品上要如实披露。

---

## 9. 参考

- 分析文档：`~/Projects/refs/studiolo-antigravity-adapter-analysis.md`
- 本机探针：`~/.hermes/cache/scratch/agy_acp_*.py`
- 现有 ACP 实现：`agent-node/agent_node/adapters/hermes.py`、`jsonrpc.py`、`cli_base.py`
- 官方：`https://antigravity.google/docs/cli/acp`、`https://antigravity.google/docs/ide/extensions/acp`、`https://antigravity.google/terms`、`https://antigravity.google/docs/faq`
- T3 Code：`docs/user/providers-antigravity.md`、`apps/server/src/provider/acp/AntigravityAcpSupport.ts`、`AntigravityProtocol.ts`
- Orca：`src/main/antigravity/antigravity-acp-launch-spec.ts`、`src/main/acp/acp-dialects/antigravity-dialect.ts`
