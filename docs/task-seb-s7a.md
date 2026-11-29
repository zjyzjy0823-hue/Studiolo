# 任务 S7a · 把 Hermes 的后台进程完成事件变成可见的工具卡

## 背景（实测）

真机 E2E（2026-11-29，S3/S6 之后）验证：回合结束后 Hermes 会推到会话 transport 的回合外帧只有两类：

| 事件 | payload |
|---|---|
| `agent.terminal.output` | `{process_id, chunk}` |
| `status.update` | `{kind: "process", text: "..."}` |

现在 `daemon.py:169 map_external_gateway_event()` 不认识它们 → 返回 `None` → **用户什么都看不到**。
（Hermes 在别的模式下会注入 `[IMPORTANT: Background process ...]` 用户消息，但当前配置（`concise`）不走那条路。）

## 目标

把这两类事件映射成前端已能渲染的帧，并归到「续写回合」里：

1. `agent.terminal.output`：
   - 生成 `ToolCallUpdate`：`callId = "proc-" + process_id`，`name = "terminal"`，`status = "running"`，`output = chunk`（累积：同 process_id 的多个 chunk 依次追加，用 `deltaOutput` 字段）。
   - 首次出现该 process_id 时先发 `ToolCall`（`status=running`），后续发 `ToolCallUpdate`。
2. `status.update`（仅 `kind == "process"`）：
   - 生成 `ToolCallUpdate`：`callId = "proc-" + 从 text 里解析出的进程名/ID（解析不到就用 "latest"）`，`status = "completed"`，`output = text`。
   - 若同一 callId 之前没有 `ToolCall`，先补一条 `ToolCall`。
3. 归属：走现有 `_on_external_session_event` 的 run 分配（`message.start` 未出现时由首次可映射帧 mint `external-*` run）。这些帧会以 `source=continuation` 的回合出现。
4. 去重：同一 `process_id` 的**完全相同 chunk** 只发一次（进程可能重复刷同一行）；`status.update` 文本按 hash 去重。
5. 不伪造 `message.user`，不改 Hermes 配置，不新增前端组件。

## 必读

- `agent-node/agent_node/daemon.py`：`map_external_gateway_event`（`:169-330`）、`_on_external_session_event`（`:455-505`）
- `src/stores/fleet.ts` 里 ToolCall/ToolCallUpdate 的渲染条件（S4 之后：非活跃 run 只追加不翻 streaming）
- `agent-node/tests/test_session_replay.py` 的外部事件用例（S2 加的）作为测试范式

## 测试

1. `agent.terminal.output` 两段 chunk → 产出 1 个 `ToolCall` + 1 个 `ToolCallUpdate`（或 2 个 update），`callId` 稳定、输出拼接正确。
2. 重复 chunk → 只发一次。
3. `status.update` → 补 `ToolCall` + 完成态 update，文本进 `output`。
4. 这两类帧都能落盘（`session_events` 里出现 `tool.call.started` / `tool.call.updated`），且 `turn.started.source == "continuation"`。
5. 既有映射（message/reasoning/tool/turn）不回归。

## 禁止

1. 不改 Hermes 适配器、不改轮询（已删）、不改设置页
2. 不改 Core/backend
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit
```
基线：`1 failed, 576 passed`；`test:fleet` 77。

## 交付格式

同以往。
