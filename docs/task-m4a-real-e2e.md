# M4a 任务：真实 E2E 冒烟 + OpenCode 托管启动就绪修复

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `c161945`。
> 目标：用真实 `codex app-server` / `opencode serve` 跑通生命周期与审批；修掉实测发现的“托管 serve 未就绪就返回”竞态。

## 允许改动

- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/scripts/e2e_native_smoke.py`（新建）
- `agent-node/tests/test_opencode_managed_ready.py`（新建）

## 明令禁止

- 不改前端、backend、其他 adapter。
- 不登录、不写凭据、不碰 `~/.codex/auth.json`。
- 不提交真实 token/email/账号 ID 到仓库；脚本输出允许包含账号 type/plan，但不要输出 email/用户 ID/任何 token。
- 不新增依赖；不 commit/push；不做无关重构。

## 背景（实测）

1. Codex 真实 app-server：
   - `probe` → ready 0.171.0。
   - `open_session` 新建 thread 成功；但**空 thread 无 rollout，`thread/fork` 报 `no rollout found`**。fork 必须在至少一轮 turn 之后。
   - 用 `thread/start` 默认 `approvalPolicy=on-request` + 本机 `danger-full-access` 时，shell 不触发审批。
   - 用 `thread/start` 的 `approvalPolicy="untrusted"` + `sandbox="read-only"` 时，shell 触发 `item/commandExecution/requestApproval`，`send_prompt` 的 `request_approval` 回调被调用，返回 `accept` 后完成。已手工验证。
2. OpenCode 真实 serve：
   - `probe` 在 `opencode serve` 刚启动时就会返回 ready，但此时 `POST /session` 可能 503；等约 8 秒后才可用。
   - 会话创建 body 支持 `permission` ruleset：
     ```json
     [{"permission":"bash","pattern":"*","action":"ask"}]
     ```
   - 该配置下 shell 会触发 permission，`request_approval` 回调返回 `allow_once` 后 `_reply_to_permission` 回 `once`，正常完成。已手工验证。
   - 1.x 空会话 fork 成功；2.x 无直接 fork。

## 实现要求

### A. 修复 OpenCode 托管启动竞态

在 `OpenCodeAdapter` 增加：

```python
async def _wait_serve_ready(self) -> None:
```

行为：

- 最多等 15 秒，每 0.5 秒一次；
- 用 `self._client()` + `_probe_api_prefix` 判断前缀；
- 前缀 `/api`：尝试 `GET /api/provider`；1.x：`GET /provider`；
- 200 且 JSON 才视为 ready；
- 如果目标端点 404，则回退检查 `GET /global/health` 200；
- 超时后静默返回（不要抛），保持兼容；
- 不读取/记录响应正文。

在 `_ensure_managed_serve` 中：

- 现有轮询检测到 `_probe_api_prefix` 非 None 时，先 `await self._wait_serve_ready()` 再 `return`；
- 循环结束仍未 ready 时也调用一次 `_wait_serve_ready()`（仍然不抛）。

不要改变外部 serve（非 managed）的行为；`_ensure_managed_serve` 本来就只处理 loopback + auto_start。

### B. 新建真实 E2E 脚本

`agent-node/scripts/e2e_native_smoke.py`，可用：

```bash
cd agent-node
.venv/bin/python scripts/e2e_native_smoke.py --with-prompts
```

行为：

- 创建 `agent-node/.e2e-tmp/` 下的临时目录（不要用系统 temp，避免 `/private` 符号链接绕过 allowed roots）。
- Codex：
  1. `probe()`、`read_account()`（只输出 type/planType，不输出 email/userId）、`read_usage()`（只输出 summary）、`list_skills(cwds=[cwd])` 数量、`read_config()` 的顶层 key 列表、`list_mcp_servers()` 的 name/status。
  2. `open_session(cwd=...)`，记录 sessionId。
  3. 若 `--with-prompts`：
     - 用 `thread/start` 的 `approvalPolicy="untrusted"`、`sandbox="read-only"` 创建 thread（通过 `adapter._ensure_proc().call`；或给 adapter 增加一个私有 helper，但不要改公共签名）；
     - `send_prompt`，model `gpt-6-luna`、effort `low`，文本 `Use the shell tool to run echo e2e-approval and report the output.`；
     - `request_approval` 记录 `(method 描述, decision)`，返回 `accept`；
     - 完成后 `fork_session`，断言新 ID != 旧 ID；`get_history` 返回 >0。
  4. 清理：`delete_session`（如果 adapter 支持）。
- OpenCode：
  1. `OpenCodeAdapter((root,), serve_url="http://127.0.0.1:4098", auto_start=True)`；`probe()`。
  2. `read_auth_status()`（只输出 connected/providers 数量）、`list_skills()` 数量、`read_config()` 顶层 key 列表、`list_models()` 数量、`service_status()`。
  3. `open_session(cwd=...)` 创建普通会话；若 `--with-prompts`，再创建一个带 `permission` ask 的会话（直接 `POST /session`，body 见背景），用 `opencode-go/hy4-flash-free` 发 prompt，记录 approval 次数。
  4. `fork_session`（1.x 应成功；2.x 允许 None）、`get_todo`、`delete_session`。
  5. `close()` 释放托管进程。
- 输出 JSON 报告到 stdout，字段：
  ```json
  {"codex": {...}, "opencode": {...}, "approvals": {"codex": 0, "opencode": 0}, "ok": true}
  ```
- 任一步失败：打印阶段和异常类型，退出码 1；不要吞异常。
- 不输出 email、userId、任何 token、BasicAuth、环境变量。

### C. 测试

`test_opencode_managed_ready.py`：

1. `_wait_serve_ready` 在 `/provider` 先 503 后 200 时返回，且只请求有限次；
2. `/provider` 404 时回退 `/global/health` 200；
3. 超时静默返回（用短 monkeypatch 或直接调用内部逻辑，不要真等 15 秒）；
4. `_ensure_managed_serve` 在 `_probe_api_prefix` 返回后调用 `_wait_serve_ready`（monkeypatch 断言调用）。
不启真实进程。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node scripts
.venv/bin/python -m pytest tests/test_opencode_managed_ready.py tests/test_adapters_and_transfer.py -q
../.venv/bin/python -m pytest tests/ -q
.venv/bin/python scripts/e2e_native_smoke.py --with-prompts
```

- 全量应保持 429+ passed。
- E2E 脚本会真实启动 `opencode serve` 和 `codex app-server`，消耗少量 Codex `gpt-6-luna` 额度；这是测试用途，允许。
- **若 Codex 的 `workspace-write` 沙箱拒绝绑定 loopback 端口**，不要把它当实现失败：保留脚本、跑完单元 gates，并在汇报里写“E2E 待外层运行”；真实 E2E 由 riri 在非沙箱终端执行。
- 不 commit；完成后按 task 文件末尾格式汇报，附 E2E JSON 报告（若已运行）。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. E2E 报告（脱敏）。
4. 与 SPEC 不一致/未完成项（文件:行）。
5. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
