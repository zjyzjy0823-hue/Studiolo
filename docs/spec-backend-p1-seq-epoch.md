# SPEC · P1 后端：会话序号跨重启连续 + 命令占坑顺序

> 执行者：Codex CLI（gpt-6.2-sol / high）
> 范围：**只改 `agent-node/`**。不改 `backend/`、`src/`、`src-tauri/`、`docs/`。
> 交付：不 commit，改完自测，按第 8 节格式报告。

---

## 0. 目标（一句话）

让"同一个会话的事件序号"**跨节点重启连续**：`epoch` 持久化、`seq` 从已落盘的最大值继续；顺带修掉"命令占坑早于可用性校验"导致同 ID 重试被静默吞掉的缺陷。

## 1. 现状（已核实，可直接引用）

| 事实 | 锚点 |
|---|---|
| 模块级 `_NODE_EPOCH = str(uuid4())`，**每个进程一个新值** | `agent-node/agent_node/session_events.py:46` |
| `SessionStream.stream_id` 默认 `uuid4().hex`，`sequence` 从 0 起 | `agent-node/agent_node/daemon.py:122-140` |
| `SessionStream.append()` 已同时输出 `seq` / `sequence` / `streamId` 三个字段 | `daemon.py:134` |
| 客户端靠 `streamId` 变化判断"换了一代"，从而清缓冲、走 snapshot | `src/stores/fleet.ts:2045-2052`（只读参考，不许改） |
| 命令去重表 `chat_commands`（16384 上限） | `daemon.py:946-961` |
| 占坑在"会话忙"判断**之前** | `daemon.py:2290` → `:2293` |
| 发送失败分支只发 `Failed`，不释放占坑 | `daemon.py` 中 `adapter.send_prompt` 的 `except Exception as err` 块 |
| `EventStore` 已有 `max_seq(session_id, epoch)` / `session_owner(...)` / `snapshot(...)` | `session_events.py:230-270` |

**语义**：`streamId` 现在的含义是"内存里这一代流"，重启就换；改造后它的含义变成"事件日志代际"，重启延续。**线协议字段名不变，只改取值语义。**

## 2. 线协议契约（冻结，不得改动字段名）

每个会话级帧必须同时包含：

| 字段 | 类型 | 语义 | 备注 |
|---|---|---|---|
| `epoch` | string | 事件日志代际，持久化 | **新增** |
| `seq` | number | 该 epoch 内单调递增 | **已存在**，取值改为持久连续 |
| `sequence` | number | 兼容字段，恒等于 `seq` | 保留，旧客户端在用 |
| `streamId` | string | 兼容字段，恒等于 `epoch` | 保留，值语义改变 |

**禁止**：删除 `sequence` 或 `streamId`；改它们的类型；把 `seq` 变成每回合重置。

## 3. 改动 A：`EventStore` 持久化 epoch

文件：`agent-node/agent_node/session_events.py`

1. 在 `_SCHEMA` 里加一张 KV 表（不要改已有表结构）：

```sql
CREATE TABLE IF NOT EXISTS node_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
```

2. 新增方法：

```python
def epoch(self) -> str:
    """读取持久化的会话事件代际；不存在时创建并落盘。"""
```

- 首次调用：生成 `uuid4().hex` 写入 `node_meta('session_epoch')`，返回它。
- 后续调用：读同一条记录，**同一个 DB 文件永远返回同一个值**。
- 线程安全：复用 `self._connection()`。

3. 新增 `def bump_epoch(self, reason: str) -> str:` —— 仅在**日志损坏/硬截断**时调用：写入新 uuid、写一行 WARNING 日志（含 reason）、返回新值。

4. `_NODE_EPOCH` 保留为默认常量但**不再被任何代码直接使用**（避免破坏导入）；所有读取路径改走 `EventStore.epoch()`。

**验收**：同一个 db 文件，进程重启两次，`epoch()` 返回值不变；删除 db 文件后重建，返回新值。

## 4. 改动 B：`SessionStream` 对齐持久 epoch / seq

文件：`agent-node/agent_node/daemon.py`

1. `SessionStream` 增加字段 `epoch: str`，`stream_id` 改为返回 `epoch`（可保留字段名，赋值时用 epoch）。
2. **创建/复活流时必须先读持久头**：`sequence` 的初值 = `store.max_seq(session_id, epoch)`（没有则 0），不再是 0。
   - 触发点：`_session_streams.setdefault(run_key, SessionStream(...))` 那一处，以及任何重建流的地方。
   - 流被淘汰（`while len(self._session_streams) > 16`）后再次使用，也必须用持久值重建，不能从 0 起。
3. `append()` 输出四字段（见第 2 节），`streamId` 填 `epoch`。
4. 若 `EventStore` 不可用（`self._session_event_log is None`，例如某些测试/裸模式），**降级为进程内 uuid**，行为与今天一致，并打一行 INFO。这条降级分支必须有测试。

**验收**：同一会话跑一轮 → 重启 daemon → 再跑一轮；第二轮的 `seq` 从第一轮最大值 +1 继续，`streamId` 与第一轮相同。

## 5. 改动 C：命令占坑顺序与释放（假幂等）

文件：`agent-node/agent_node/daemon.py`

1. **先 preflight 再占坑**：
   - 先算 `busy = self._session_busy(run_key)`；
   - 若 `busy` 且没有可用的 `steer`（`cmd != "prompt.send"` 或适配器无 `steer` 属性），直接 `raise ValueError("当前会话已有任务运行中")`，**不占坑**；
   - 否则再 `_claim_prompt_command`；重复则仍回 `DuplicateIgnored`（保持现状行为）。
2. **新增 `_release_prompt_command(command_id)`**：从 `chat_commands` 删除该条（按 `_command_scope` + `sha256(command_id)`），`sqlite3.Error` 只记 WARNING 不抛。
3. **释放时机**（只在这两处，别扩大）：
   - `create_git_checkpoint` 抛异常时；
   - `adapter.send_prompt` 抛异常、且 `turn_state["runId"]` 仍为空（回合根本没起来）时。
   - 插话成功路径**不释放**（那算已受理）。
4. 已有测试 `agent-node/tests/test_agent_node.py::test_busy_session_only_steers_prompts` 的行为必须保持：忙碌 + 有 steer → `SteerAccepted`/`SteerRejected`，第二次同 ID → `DuplicateIgnored`；忙碌 + 无 steer → `Failed`。

**这个文件是你（JY）在改的文件，Codex 不许编辑它**；若某条断言因为新行为必须改，写进报告，不要动它。

## 6. 测试要求（新文件，别动老文件）

新建 `agent-node/tests/test_p1_epoch_and_claim.py`，至少覆盖：

1. `epoch()` 稳定：同库两次实例化返回同值。
2. `epoch()` 在空库创建后落盘（第二次不重新生成）。
3. `bump_epoch()` 改变值并返回新值。
4. `max_seq()` 作为流初始 `sequence`：预置 3 条事件 → 新建 `SessionStream` → 下一次 `append()` 的 `seq == 4`。
5. 帧四字段齐全且 `sequence == seq`、`streamId == epoch`。
6. `EventStore` 不可用时降级为进程内 uuid（不打异常）。
7. 忙碌且无 steer：命令**没有**被占坑（同 ID 再进来不会被 `DuplicateIgnored`）。
8. 插话成功：占坑**保留**（同 ID 再进来是 `DuplicateIgnored`）。
9. checkpoint 抛异常：占坑被释放。
10. `send_prompt` 抛异常且无 runId：占坑被释放。

## 7. 明令禁止

- ❌ 不 commit、不 push、不建分支。
- ❌ 不改 `backend/**`、`src/**`、`src-tauri/**`、`docs/**`。
- ❌ 不改 `agent-node/tests/test_agent_node.py`（里面有用户未提交的改动）。
- ❌ 不改 `agent-node/agent_node/adapters/**` 的行为；只允许必要的 import。
- ❌ 不改 `chat_commands` 的 16384 上限、不改 `_command_scope` 的推导方式。
- ❌ 不删 `sequence` / `streamId` 兼容字段，不改字段名。
- ❌ 不顺手重构 `daemon.py` 的其它部分（这个文件 2629 行，本轮只碰上面点名的位置）。
- ❌ 不改 `_pending_approvals` 的 300 秒超时（那是下一阶段）。

## 8. 交付报告格式

```
## 改动文件
- <path> (+N/-M)

## 逐条对照
- 改动 A：…（实现位置 文件:行号）
- 改动 B：…
- 改动 C：…

## 测试
- 新文件 test_p1_epoch_and_claim.py：N passed
- 既有 test_agent_node.py：N passed（未编辑）
- 其它受影响套件：<名称> N passed

## 与 SPEC 不一致之处
- （无则写"无"；有则写清哪条、为什么、影响是什么）
```

## 9. 额度耗尽时

保留已完成改动，**不要 revert**；在报告开头写清：完成到哪一步、跑过哪些测试、下一步从哪继续。
