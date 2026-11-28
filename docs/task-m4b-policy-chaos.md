# M4b 任务：政策开关 + 原生通道 chaos 用例

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `3b0481a`。
> 目标：把 SPEC 的 deployment/auth_mode 政策开关落到 Codex probe；补一组 chaos 回归，覆盖断流、500、HTML 200、初始化超时。

## 允许改动

- `agent-node/agent_node/policy.py`（新建）
- `agent-node/agent_node/adapters/codex.py`
- `agent-node/tests/test_policy.py`（新建）
- `agent-node/tests/test_chaos_native.py`（新建）

## 明令禁止

- 不改前端、backend、OpenCode adapter、daemon。
- 不做登录/登出/凭据写入。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## A. policy.py

```python
@dataclass(frozen=True)
class DeploymentPolicy:
    deployment: str = "local"          # local | open_source | commercial | hosted
    codex_auth_mode: str = "app_server"  # app_server | siwc | api_key

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DeploymentPolicy": ...
    def codex_app_server_allowed(self) -> bool: ...
    def validate(self) -> None: ...
```

规则：

- env：`STUDIOLO_DEPLOYMENT`、`STUDIOLO_CODEX_AUTH_MODE`；缺省 local / app_server；
- 白名单校验，非法值 `validate()` 抛 `ValueError`；
- `codex_app_server_allowed()`：`deployment in ("local", "open_source")` 才 True；`commercial`/`hosted` 即使 auth_mode 不是 app_server 也 False（当前 CodexAdapter 只会 app-server，未实现 SIWC/API key）。
- 不做 I/O；纯函数，便于测试。

## B. CodexAdapter 接入

- `__init__` 增加 `policy: DeploymentPolicy | None = None`，默认 `DeploymentPolicy.from_env()`；
- `probe()`：先做二进制探测；若 `not self.policy.codex_app_server_allowed()`，返回 `replace(probe, status="unavailable")`；
- 不改变 `capabilities`；不记录/输出账号或 token；
- 其它方法不主动拒绝（probe 已标记 unavailable，daemon 不会派发）。

## C. chaos 用例

新建 `test_chaos_native.py`，全部用 MockTransport / fake，不启真实进程：

1. **Codex 未知/畸形 server request 不崩**：
   - `await adapter._on_server_request("item/commandExecution/requestApproval", {"threadId":"t","itemId":"i","command":"echo"})` 无 active turn → 返回 `{"decision":"decline"}`（或当前实现对应值），不抛；
   - 未知方法 `"unknown/method"` → 返回 `None` 或抛 `UnsupportedServerRequest`，断言不会挂起；按当前 `build_response` 行为写。
2. **Codex initialize 超时**：
   - monkeypatch `StdioJsonRpcProcess` 为 fake：`start()` True、`call("initialize")` 抛 `TimeoutError`、`stop()` 记录；
   - `_ensure_proc()` 抛 `RuntimeError("Codex app-server initialize timed out")`，且 `stop` 被调用、`_proc=None`。
3. **OpenCode v2 事件流 500**：
   - MockTransport：`/api/info` 200 JSON 2.x、`/api/session/.../prompt` 204、`/api/event` 500；
   - `send_prompt` 抛 `httpx.HTTPStatusError`，不挂起；断言没有 `Completed` 事件。
4. **OpenCode `/api/info` HTML + `/global/health` 200**：
   - `_detect_generation` 返回 `"2.x"`（或 `_detect_api_prefix` 为 `/api`）；
   - 证明 HTML 200 不会被误判为 unavailable。
5. **OpenCode history HTML 200**：
   - `_reconcile_v2_terminal` 返回 `None`，不抛；
   - `_optional_json` 的 HTML 守卫生效。
6. **OpenCode skills/config HTML 200**：
   - `list_skills() == []`、`read_config() is None`，不抛。

## D. 测试

`test_policy.py`：

- 默认 local/app_server → allowed；
- `open_source` → allowed；
- `commercial`/`hosted` → not allowed，即使 auth_mode=siwc/api_key；
- 非法 deployment/auth_mode → `validate()` 抛 ValueError；
- env 覆盖与空值回退。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_policy.py tests/test_chaos_native.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 全量应保持 436+ passed。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
