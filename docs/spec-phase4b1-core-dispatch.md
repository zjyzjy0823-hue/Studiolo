# SPEC · Phase 4-b1：Core 侧派发器与回执（只改 backend）

> 前置：P4-a 已落地（`03d2ae7`，Run/Task/Dispatch/Gate 四张表 + 状态机 + 租约回收）。
> 本轮让 Core **能派活**：把 ready 的 Task 变成一个带租约的 Dispatch，调节点；节点回执后推进 DAG。
> **节点侧本轮不动**（P4-b2 才加 `orch.dispatch` 命令），所以本轮用假节点测。

---

## 1. 契约（P4-b2 会照这个实现，先定死）

### 1.1 Core → 节点（一次性 RPC，复用 `fleet_hub.call_node_rpc`）

帧：

```json
{"type": "orch.dispatch", "requestId": "<dispatch_id>",
 "runId": "...", "taskId": "...", "dispatchId": "...", "attempt": 1,
 "provider": "codex|opencode|hermes|antigravity|openclaw",
 "prompt": "...", "cwd": "...|null", "leaseSeconds": 600}
```

节点回执（RPC 的返回值）：

```json
{"ok": true, "sessionId": "...", "provider": "..."}
{"ok": false, "code": "node_offline|busy|unsupported_provider|rejected", "error": "..."}
```

### 1.2 节点 → Core（HTTP，节点令牌鉴权）

```
POST /api/v1/orch/dispatches/{dispatch_id}/report
Authorization: Bearer sn_live_...
```

```json
{"state": "succeeded" | "failed",
 "sessionId": "...", "turnId": "...|null",
 "summary": "一句话结果", "errorCode": "..."|null,
 "usage": {"in": 1, "out": 2}|null}
```

- 鉴权：`sn_live_` 节点令牌；`workspace_id` 只从令牌取
- 幂等：同一 dispatch **终态后重复上报返回 200 + `changed=false`**
- 状态非法（比如 dispatch 已被租约回收置 `expired`）→ 仍返回 200，但 `changed=false`，不报错（节点可能只是来晚了）
- 所有读 `orch_*` 的操作必须包 `workspace_scope(workspace_id)`

## 2. 派发器 `backend/app/orch/dispatcher.py`

```python
async def dispatch_ready_tasks(db: Session, run: OrchRun, *, hub, now=None) -> list[str]
```

对每个 `status == "ready"` 且**没有活跃 Dispatch**（`queued/leased/running`）的 Task：

1. 决定目标节点：Task 的 `payload_json.nodeId` 优先；否则用 Run 的 `summary_json.defaultNodeId`；都没有 → 跳过（保持 ready，不报错）
2. 校验 provider 在白名单内、节点在线（`hub.get_online_node`）
3. 建 Dispatch：`status="queued"`、`attempt = task.attempts + 1`
4. 调 `hub.call_node_rpc(workspace_id, node_id, frame, timeout=30)`
5. `ok=False` → Dispatch 置 `failed`（`error_code` 记 node 返回的 code），Task 回 `ready`（`attempts` 不增，因为没真正跑）；同一次调用里**不要重试**
6. `ok=True` → Dispatch 置 `leased`，`lease_expires_at = now + leaseSeconds`，Task 置 `dispatched`；记住 `session_id`

**并发安全**：同一个 Task 不能出现两个活跃 Dispatch。用 `SELECT ... FOR UPDATE SKIP LOCKED` 按 Run 加锁（和 `leases.py` 一样的先父后子顺序）。

## 3. 接线点

1. `POST /orch/runs` 建完 Run 后，若开关打开 → 调一次 `dispatch_ready_tasks`
2. 回执处理完（Task 变 succeeded/failed）→ 再调一次（让下一个 Task 起来）
3. 租约回收（`leases.py`）把 Task 打回 `ready` 后 → 也调一次
4. 兜底：`run_lease_reaper` 的循环里，每轮顺带扫一次"有 ready Task 但没活跃 Dispatch"的 Run（防止漏派）

## 4. 开关（默认关）

```python
orch_dispatch_enabled: bool   # env STUDIOLO_ORCH_DISPATCH，默认 false
```

- 关闭时：`dispatch_ready_tasks` 直接 return，**不建 Dispatch、不发 RPC**。Task 停在 `ready`，Run 停在 `running`（可读、可取消）
- 打开时：按上面流程走

放在 `backend/app/config.py` 的 runtime config 里，和 `require_core_mode` 同一套读法。

## 5. 路由 `POST /orch/dispatches/{id}/report`

放在 `backend/app/orch/routes.py`，但**用的是节点令牌鉴权**（`node_from_token`），不是用户 JWT——和其它 orch 路由分开。

## 6. 禁止

- ❌ 不改 `agent-node/**`（节点命令是 P4-b2）
- ❌ 不改 `src/**`
- ❌ 不动 P1/P2/P3 的表与代码
- ❌ 不做自动选节点（只认 payload 里指定的 nodeId）
- ❌ 不做心跳续租（固定租约，到期由 reaper 回收）
- ❌ 不 commit

## 7. 测试 `backend/tests/test_orch_dispatch.py`

用一个假的 hub（记录调用、可配置返回）：

1. 开关关闭 → 一个 RPC 都不发，Dispatch 不建
2. 开关打开 + 节点在线 → 建 Dispatch（leased）、Task 变 dispatched、RPC 帧字段正确
3. 节点返回 `ok=false` → Dispatch `failed`、Task 回 `ready`、下次还能再派
4. 同一 Task 连调两次 `dispatch_ready_tasks` → 只产生一个活跃 Dispatch
5. 回执 `succeeded` → Dispatch succeeded、Task succeeded、下一个 Task 变 ready 并**自动派发**
6. 回执重复上报 → `changed=false`，不重复推进
7. 租约回收后（Task 回 ready）→ 再调派发器会派第二次、`attempt=2`
8. 没有指定 nodeId → 不派发，Task 保持 ready
9. provider 不在白名单 → Dispatch `failed` + 不调 RPC

## 8. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 接线点
- 文件:行号（建 Run / 回执 / 回收 / 兜底扫描）

## 帧样例
- Core → 节点的真实帧（脱敏）

## 测试
- test_orch_dispatch.py：N passed
- backend 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
