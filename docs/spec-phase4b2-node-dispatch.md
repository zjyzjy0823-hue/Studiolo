# SPEC · Phase 4-b2：节点接住 `orch.dispatch` 并回执

> 前置：P4-b1 已落地（`04b9db7`，Core 会派发并等回执，契约见 `docs/spec-phase4b1-core-dispatch.md` §1）。
> 本轮只做**节点侧**，让节点真的能接活、干活、回报。默认关闭。

---

## 1. 契约（照抄 P4-b1，不许改字段名）

### 1.1 收到（Core → 节点，一次性 RPC）

```json
{"type": "orch.dispatch", "requestId": "<dispatch_id>", "runId": "...", "taskId": "...",
 "dispatchId": "...", "attempt": 1, "provider": "codex|opencode|hermes|antigravity|openclaw",
 "prompt": "...", "cwd": "...|null", "leaseSeconds": 600}
```

**同步返回**（在回合开始前就返回，不要等干完）：

```json
{"ok": true, "sessionId": "..."}
{"ok": false, "code": "disabled|busy|unsupported_provider|duplicate|rejected", "error": "..."}
```

### 1.2 上报（节点 → Core，HTTP）

```
POST {core_url}/api/v1/orch/dispatches/{dispatchId}/report
Authorization: Bearer {node_token}
{"state": "succeeded"|"failed", "sessionId": "...", "turnId": "...|null",
 "summary": "≤200 字的结果摘要", "errorCode": null|"...", "usage": {...}|null}
```

## 2. 节点实现 `agent_node/orch.py`（新文件）

### 2.1 接收

```python
class OrchDispatcher:
    def __init__(self, *, config, send_prompt, session_busy, core_url, node_token, transport=None)
    async def handle(self, frame: dict) -> dict   # 返回上面的同步响应
```

`handle` 的顺序（顺序很重要）：

1. 开关关闭 → `{"ok": false, "code": "disabled"}`
2. `dispatchId` 已在内存表里 → 原样返回上次的 `{ok, sessionId}`（**幂等，别开第二个会话**）
3. provider 不在支持列表 → `unsupported_provider`
4. `session_busy` → `busy`
5. 起会话（复用现有的 prompt 发送路径，见 §3），记下 `dispatchId → (session_id, run_id, task_id, provider)`
6. 返回 `{"ok": true, "sessionId": sid}`

**内存表即可**：节点重启后映射丢失，Core 的租约回收会兜底重派（这正是租约存在的意义）。但要在模块 docstring 里写明这个取舍。

### 2.2 回执

复用 daemon 现有的 `turn.ended` 落盘路径（P1-b 已经在 `record()` 之后拿到 `ended` 布尔值并通知上传器）。在同一个位置再加一个钩子：

- 若该 `(provider, sessionId)` 在 `dispatchId` 映射里 → 组装 report 并 **异步** POST（`fire-and-forget`，绝不阻塞回合结束）
- `succeeded` / `failed` 取 `turn.ended.payload.status`
- `summary` 取该回合最后一条 assistant 文本，截到 200 字；取不到就写 `""`
- `turnId` 用 `frame["turnId"]`
- POST 失败：**不重试**（Core 侧有租约兜底），只记一行 WARNING（不带正文）

### 2.3 上报成功后

从内存表删掉该 `dispatchId`。

## 3. 起会话怎么做

**不要新写一套**：复用 `daemon` 里 `prompt.send` 那条路径（同一个 provider 适配器、同一套 busy 校验、同一套流）。包一个内部函数 `send_orch_prompt(provider, session_id, prompt, cwd)`：

- 没有 `sessionId` → 新建会话（用适配器现有的 create/new 能力）
- 有 `cwd` → 传下去；没有就不传

具体的函数名以 `daemon.py` 里 `prompt.send` 的实现为准，照着调用。

## 4. 接线

`daemon.py` 的命令分发处（和其它 `elif cmd == "..."` 并列）加：

```python
elif cmd == "orch.dispatch":
    result = await self._orch_dispatcher.handle(frame)
    await send_back({"type": "OrchDispatchResult", "requestId": frame.get("requestId"), **result})
```

> Core 侧已经按 `OrchDispatchResult` + `_rpcId` 关联（P4-b1 的 report 里写的），帧名必须是这个。

## 5. 开关（默认关）

`agent_node/config.py` 加：

```python
orch_dispatch_enabled: bool = False      # 配置键 orchDispatchEnabled，环境变量 STUDIOLO_ORCH_DISPATCH
```

关闭时 `handle()` 直接回 `disabled`，**绝不起会话**。

## 6. 禁止

- ❌ 不改 `backend/**`（Core 侧已定稿）
- ❌ 不改 `src/**`
- ❌ 不动 P1/P2 的上传路径、不动事件日志的写入
- ❌ 不在回合结束路径上做同步 HTTP（必须 fire-and-forget）
- ❌ 不把正文/令牌写进日志
- ❌ 不 commit

## 7. 测试 `agent-node/tests/test_orch_dispatch.py`

1. 开关关闭 → 返回 `disabled`，不起会话
2. 正常派发 → 起一个会话、返回 `sessionId`、内存表有记录
3. 同一 `dispatchId` 再来一次 → 返回同一个 `sessionId`，**只起一次会话**
4. provider 不支持 → `unsupported_provider`
5. 会话忙 → `busy`
6. 回合结束（`turn.ended` completed）→ 发出 report，体里 `state=succeeded`、`turnId` 正确、`summary` ≤200 字
7. 回合失败（`turn.ended` failed）→ report `state=failed`
8. report 的 POST 失败 → 不抛、不影响回合结束、不重试（断言只发了一次）
9. 上报成功后映射被清理

## 8. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 接线点
- daemon.py:行号（命令分发 / turn.ended 钩子）

## 测试
- test_orch_dispatch.py：N passed
- agent-node 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
