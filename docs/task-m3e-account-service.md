# M3e 任务：账号 / 用量 / 认证状态 / OpenCode 托管服务状态

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `6b9e603`。
> 目标：补齐账号、历史用量、认证状态、OpenCode 托管服务状态的**只读**接口；不做登录/登出/支付/购买。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_native_account.py`（新建）
- `agent-node/tests/test_agent_node.py`（如需补 daemon 用例）

## 明令禁止

- 不做登录/登出/OAuth/token 写入；不碰 `~/.codex/auth.json`。
- 不返回任何 token、api key、cookie、authorization；账号信息只返回 type/email/plan/workspace 名称。
- 不改前端、backend；不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## 现状

- Codex 已有 `read_subscription_quota()` → `account/rateLimits/read`；额度面板可用。
- Codex 还有 `account/read`、`account/usage/read` 未接。
- OpenCode 已有 `read_subscription_quota()`；有 `/provider`、`/provider/auth`、`/config/providers` 未接。
- OpenCode 已有 `auto_start` 和 `_ensure_managed_serve()`，但没有服务状态接口。

## 实现要求

### A. CodexAdapter

```python
async def read_account(self) -> dict[str, Any] | None:
async def read_usage(self) -> dict[str, Any] | None:
```

`read_account`：

1. `proc.call("account/read", {}, timeout=10)`；
2. 取 `account` dict；返回只读字段：
   ```python
   {"type": account.get("type"), "email": account.get("email"),
    "planType": account.get("planType"), "workspaceName": account.get("workspaceName")}
   ```
3. 不返回 `userId`、`workspaceRouting`、任何 token；
4. `-32601`/超时/坏响应 → `None`；其他 RPC 错误向上抛。

`read_usage`：

1. `proc.call("account/usage/read", {}, timeout=10)`；
2. 取 `summary` dict（lifetimeTokens/peakDailyTokens/longestRunningTurnSec/currentStreakDays/longestStreakDays）；
3. `dailyUsageBuckets` 取最后 90 条，映射 `{"date": startDate, "tokens": tokens}`；
4. 返回 `{"summary": summary, "daily": buckets}`；
5. 坏响应 → `None`；`-32601`/超时 → `None`。

### B. OpenCodeAdapter

```python
async def read_auth_status(self) -> dict[str, Any] | None:
def service_status(self) -> dict[str, Any]:
```

`read_auth_status`：

1. `async with self._client()`；`prefix = await self._detect_api_prefix(c)`；
2. 先取 providers：
   - 2.x 尝试 `GET /api/provider`，失败再 `GET /provider`；
   - 1.x `GET /provider`；
   - 带 `directory`（`_default_cwd` 或 `allowed_roots[0]`）。
3. 取 `all` / `connected` / `default`：
   - `providers`: `all` 里的 `id` 列表（没有 id 就跳过）；
   - `connected`: 字符串列表；
   - `default`: 原样 dict（provider→model id）。
4. 再取 auth methods：`GET {prefix}/provider/auth`（2.x 若 404 回退 `/provider/auth`）；
   - 返回 dict provider→list；每个 method 只保留 `type`/`label`/`name` 字符串字段；
5. 返回：
   ```python
   {"providers": [...], "connected": [...], "default": {...}, "authMethods": {...}}
   ```
6. 两个 GET 都失败 → `None`；单个 auth methods 失败 → `authMethods={}`，不整体失败。

`service_status`（同步）：

```python
return {
  "serveUrl": self.serve_url,
  "autoStart": bool(self.auto_start),
  "managed": self._managed_proc is not None,
  "running": bool(self._managed_proc and self._managed_proc.returncode is None),
  "pid": self._managed_proc.pid if self._managed_proc and self._managed_proc.returncode is None else None,
}
```

不返回密码、BasicAuth、token。

### C. daemon 只读命令

在 `handle_command` 增加：

| 命令 | adapter 方法 | 返回类型 |
|---|---|---|
| `provider.account.read` | `read_account` | `ProviderAccountSnapshot` |
| `provider.usage.read` | `read_usage` | `ProviderUsageSnapshot` |
| `provider.auth.read` | `read_auth_status` | `ProviderAuthSnapshot` |
| `provider.service.status` | `service_status`（同步） | `ProviderServiceSnapshot` |

统一规则：

- adapter 没有方法 → `ValueError("当前适配器不支持 ...")`；
- 返回 `None` → `ValueError("上游未返回 ...")`；
- 成功帧带 `provider`，`requestId` 由 `send_back` 自动附加；
- 不要在这些帧里加 token/密码。

### D. 测试

新建 `test_native_account.py`：

1. Codex `read_account`：
   - fake RPC 返回完整 `account/read`；断言只保留 type/email/planType/workspaceName，且不含 userId/workspaceRouting；
   - `-32601`/超时/坏响应 → `None`。
2. Codex `read_usage`：
   - 返回 summary + 100 个 buckets；断言只保留最后 90 个、字段映射；
   - 缺 summary → `None`。
3. OpenCode `read_auth_status`：
   - MockTransport 1.x `/provider` + `/provider/auth`；断言 providers/connected/default/authMethods；
   - 2.x `/api/provider` 命中时不请求 `/provider`；
   - `/provider/auth` 404 → `authMethods={}`，其余字段保留；
   - `/provider` 404 → `None`。
4. `service_status`：
   - 无 managed → `{managed:False,running:False,pid:None}`；
   - fake `_managed_proc` returncode None → running True/pid；
   - returncode 0 → running False/pid None。
5. daemon 四个命令：
   - fake adapter 返回数据；断言帧类型和字段；
   - 方法缺失/返回 None → Failed。
6. 不启真实进程/服务。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_native_account.py tests/test_agent_node.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 根 `.venv` 全量应保持 383+ passed。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
