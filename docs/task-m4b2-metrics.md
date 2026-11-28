# M4b2 任务：只读指标 + 关键路径耗时 + 脱敏约束

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `0279b82`。
> 目标：给 Codex/OpenCode 原生通道加轻量指标与耗时，daemon 暴露只读快照；不接 Prometheus、不写数据库、不记录凭据。

## 允许改动

- `agent-node/agent_node/metrics.py`（新建）
- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_metrics.py`（新建）

## 明令禁止

- 不改前端、backend。
- 不引入依赖；不 commit/push；不做无关重构。
- 指标/日志中不得出现 token、api key、cookie、authorization、密码、账号 email/userId。
- 不改现有断言来“让它过”。

## A. metrics.py

```python
@dataclass
class MetricsRegistry:
    counters: dict[str, int]
    timings: dict[str, list[float]]

    def inc(self, name: str, amount: int = 1) -> None: ...
    def observe(self, name: str, ms: float) -> None: ...
    def snapshot(self) -> dict[str, Any]: ...
```

- `snapshot()` 返回：
  ```python
  {"counters": {...}, "timings": {name: {"count": n, "avgMs": ..., "p95Ms": ..., "maxMs": ...}}}
  ```
- 计时列表每项最多保留 200 个样本（环形/截断均可），避免长期增长；
- 线程安全：用 `threading.Lock`；不在指标里存字符串值（只存数字）；
- 空 timing 不输出。

## B. CodexAdapter

- `__init__`：`self.metrics = MetricsRegistry()`。
- `_on_server_request`：开头 `metrics.inc("server_requests")`；`method in APPROVAL_METHODS` 时 `metrics.inc("approvals")`。
- `_dispatch_notification`：开头 `metrics.inc("notifications")`。
- `send_prompt`：
  - 开头 `started = time.monotonic()`、`metrics.inc("prompts")`；
  - 现有 `finally` 中 `metrics.observe("prompt_duration_ms", (time.monotonic()-started)*1000)`；
  - 如果 `turn.done` 抛出异常，不改现有异常路径；失败计数可选，不强制。

## C. OpenCodeAdapter

- `__init__`：`self.metrics = MetricsRegistry()`。
- 把现有 `async def send_prompt(...)` 改名为 `_send_prompt_impl(...)`（签名不变），新增同名 `send_prompt` 包装：
  ```python
  async def send_prompt(self, **kwargs):
      started = time.monotonic()
      self.metrics.inc("prompts")
      try:
          await self._send_prompt_impl(**kwargs)
      except Exception:
          self.metrics.inc("prompt_failures")
          raise
      finally:
          self.metrics.observe("prompt_duration_ms", (time.monotonic() - started) * 1000)
  ```
  保持调用方兼容，位置参数/关键字参数行为不变（显式写出与 `_send_prompt_impl` 相同的参数签名，不要用 `**kwargs` 以免类型问题）。
- `_reply_to_permission`：开头 `metrics.inc("permission_requests")`。
- `_reconcile_v2_terminal`：调用时 `metrics.inc("stream_reconciles")`（成功/失败都计）。
- `_send_prompt_v2` 的 `stream.status_code != 200` 分支：`metrics.inc("upstream_errors")`。

## D. daemon

新增命令：

```python
elif cmd == "provider.metrics.snapshot":
    metrics = getattr(adapter, "metrics", None)
    if metrics is None:
        raise ValueError("当前适配器没有指标")
    await send_back({"type": "ProviderMetricsSnapshot", "provider": provider, "metrics": metrics.snapshot()})
```

- 放在 `provider.*` 只读命令附近；
- 不把 `frame` 或配置写入指标；
- 失败帧沿用现有统一错误路径。

## E. 测试

`test_metrics.py`：

1. `MetricsRegistry`：
   - inc 累计；observe 计算 count/avg/p95/max；
   - 超过 200 个样本只保留最近 200；
   - `snapshot()` 不包含非数字字段。
2. Codex：
   - fake `_on_server_request` 调用后 `server_requests` 计数；approval 方法再增 `approvals`；
   - `send_prompt` 成功/失败后 `prompts` 计数和 `prompt_duration_ms` 有样本（可用 fake proc / 简化）。
3. OpenCode：
   - wrapper 成功/异常分别计数 `prompts`/`prompt_failures`；
   - `_reply_to_permission` 增加 `permission_requests`（用 MockTransport）。
4. daemon：
   - fake adapter 带 metrics；`provider.metrics.snapshot` 返回 `ProviderMetricsSnapshot`；
   - adapter 没有 metrics → Failed。
5. 脱敏断言：指标 snapshot 的 JSON 文本不含 `token`/`sk-`/`@` 等敏感样例（构造一个 config-like dict 不应进入指标）。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_metrics.py tests/test_chaos_native.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 全量应保持 457+ passed。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
