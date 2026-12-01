# SPEC · Phase 4-b3c：补两个小缺口（Core + 节点）

> 前置：P4-b3a（Core 打标）、P4-b3b（节点打标）都已上线，实测 `kind=orch` 与
> `[orch:…]` 标题都生效。本轮只补两个小口子，**不引入任何新机制**。

---

## 1. 缺口一：标题里是 taskId，不是可读的 taskKey（改 backend）

Core 派发帧（`backend/app/orch/dispatcher.py:104-110`）目前是：

```python
{"type": "orch.dispatch", "requestId": dispatch.id,
 "runId": run_id, "taskId": task.id, "dispatchId": dispatch.id, "attempt": dispatch.attempt,
 "provider": provider, "prompt": ..., "cwd": ..., "leaseSeconds": LEASE_SECONDS}
```

**加两个字段**：

```python
"taskKey": task.task_key,
"taskTitle": task.title,
```

- 节点已经能接收（`agent_node/orch.py` 里缺字段时回退到 taskId），所以**节点不用改**
- 两个字段都要限长（`task_key` ≤64、`title` ≤200，本来就是这么存的）

## 2. 缺口二：节点侧栏列表还在显示编排会话（改 agent-node）

`agent_node/daemon.py:1871-1875` 的 `sessions.list`：

```python
items = await adapter.list_sessions(page=..., limit=...)
items = await asyncio.to_thread(lambda: [self._remember_session_checkout(provider, row, projects=projects) for row in items])
await send_back({"type": "SessionsSnapshot", "provider": provider, "sessions": items})
```

改成：**过滤掉标题以 `[orch:` 开头的会话**，再返回。

要求：

- 只过滤 `sessions.list` 的返回，**不要**动 `session.open` / `session.history`（按 id 打开编排会话仍然要能用）
- 帧里带 `includeOrch: true`（布尔）时**不过滤**，全量返回（看板/调试用）
- 过滤发生在 `_remember_session_checkout` 之前还是之后都行，但**不要**给被过滤掉的会话留副作用（现在这个函数会记 cwd 缓存；过滤后不该再记）
- 分页语义：过滤后这一页可能变少，**不要**为了凑数再拉下一页（保持简单，下一页照常翻）

## 3. 禁止

- ❌ 不改 `src/**`
- ❌ 不改 P1/P2 的上报与回填
- ❌ 不改 Core 的 ingest 契约（P4-b3a 已定稿）
- ❌ 不改 `session.history` / `session.open` / snapshot 的行为
- ❌ 不 commit

## 4. 测试

**backend**（加到 `backend/tests/test_orch_dispatch.py` 或新文件都行）：
1. 派发帧里带 `taskKey` 与 `taskTitle`，值与 Task 一致
2. `task_key` 很长的任务，字段被原样传递（不截断到 Core 侧再截）

**agent-node**（新文件 `agent-node/tests/test_sessions_list_filter.py`）：
1. 列表里混着普通会话与 `[orch:…]` 会话 → 默认只返回普通会话
2. `includeOrch: true` → 全都返回
3. 被过滤掉的会话不写进 cwd 缓存
4. `session.open` 对 `[orch:…]` 会话仍然成功（不受过滤影响）

## 5. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 测试
- backend：N passed（含既有 test_orch_dispatch 13）
- agent-node：N passed（含既有 test_orch_label 7）
- 两侧全量：N passed / N failed

## 与 SPEC 不一致之处
```
