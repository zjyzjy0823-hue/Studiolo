# M2d 任务：OpenCode 会话模型切换 + 变体校验

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `50456b5`，M2c 已提交。
> 目标：让 OpenCode 2.x 的 `session.model.set` 真正可用；并在发送 prompt 前校验 model variant，避免服务端静默忽略非法档位。

## 允许改动

- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/tests/test_opencode_todo.py` 或新增 `agent-node/tests/test_opencode_models.py`
- `agent-node/tests/test_adapters_and_transfer.py`（如需补现有断言）

## 明令禁止

- 不改前端、backend、Codex adapter。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”；旧断言依赖“OpenCode 不支持切模型”的，按新行为更新并保留业务语义。

## 现状

- `OpenCodeAdapter` 没有 `set_session_model`；daemon `session.model.set` 调基类返回 `None`，前端会显示“当前适配器不支持直接切换会话模型”。
- 2.x 有 `POST /api/session/{id}/model`，body `{"model":{"providerID","id","variant"?}}`，返回 204。
- `_send_prompt_v1` / `_send_prompt_v2` 直接传 `variant`，没有校验模型是否支持该档位；`list_models()` 已经解析出每个模型的 `efforts`，但没有缓存。

## 实现要求

### A. 缓存模型档位

`__init__` 增加：

```python
self._model_efforts: dict[str, set[str]] = {}
```

`list_models()` 在组装每个模型时：

- 把 `full_id`（如 `opencode-go/deepseek-v4.1-flash`）映射到 `set(efforts)`；
- 若同一个 full_id 多次出现，合并而不是覆盖；
- 不影响现有返回结构。

### B. 变体校验

新增纯函数或方法：

```python
def _validate_model_variant(self, model_id: str, effort: str | None) -> None:
    if not model_id or not effort:
        return
    allowed = self._model_efforts.get(model_id)
    if allowed and effort not in allowed:
        raise ValueError(f"模型 {model_id} 不支持档位 {effort}；可选：{', '.join(sorted(allowed))}")
```

调用点：

- `send_prompt` 的 v1 分支：在构造 `payload["variant"]` 之前调用。
- `_send_prompt_v2`：在 `model_obj["variant"] = options["effort"]` 之前调用。
- 未知模型（`_model_efforts` 没有该 key）不要报错，交给服务端判断。
- `model` 含 `/` 时按完整 id 查；不含 `/` 时按现有逻辑拼 `opencode-go/<model>` 后再查。

### C. set_session_model

新增：

```python
async def set_session_model(self, *, session_id: str, model_id: str) -> dict[str, Any] | None:
```

行为：

1. `async with self._client()`；`prefix = await self._detect_api_prefix(c)`。
2. 只支持 2.x：`prefix != "/api"` → 返回 `None`（1.x 不支持直接切模型）。
3. 解析 `model_id`：
   - 含 `/`：`provider, model = model_id.split("/", 1)`
   - 不含 `/`：`provider, model = "opencode-go", model_id`
4. POST `/api/session/{session_id}/model`，body：
   ```json
   {"model": {"providerID": provider, "id": model}}
   ```
5. `self._require_json_or_no_content(res)`；204 视为成功。
6. 返回 `{"currentModel": model_id}`（与 daemon `ContextUsage` 的 `currentModel` 字段对齐）。
7. 404 `SessionNotFoundError` 直接抛出；不要吞掉。
8. 不要改动 session 的 agent/prompt 逻辑。

### D. 测试

至少覆盖：

1. 2.x `set_session_model`：
   - MockTransport 断言 POST path、body `providerID/id`、204 返回；
   - 返回 `{"currentModel": "opencode-go/deepseek-v4.1-flash"}`。
2. 1.x `set_session_model`：
   - 返回 `None`，不 POST `/model`。
3. 变体校验：
   - `list_models` 后，合法 variant 通过；
   - 非法 variant 抛 `ValueError`，消息含可选档位；
   - 未知模型不抛。
4. v1/v2 prompt：
   - 非法 variant 在发送 prompt 前失败（不产生 prompt 请求）。
   - 合法 variant 仍按原逻辑带上。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_opencode_models.py tests/test_opencode_todo.py tests/test_adapters_and_transfer.py -q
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
