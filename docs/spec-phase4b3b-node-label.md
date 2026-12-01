# SPEC · Phase 4-b3b：节点侧打标与扫描优化（只改 agent-node）

> 前置：P4-b3a 已完成（`f07a69d`，Core 认 `session.dispatchId`，默认隐藏 orch 会话）。
> 本轮让节点真的把标记发出去，并修掉 agy 指出的扫描性能隐患。

---

## 1. 三件事

### ① 编排会话要有可辨认的标题

现在三个派发会话的标题都是 `Hermes (Projects)`，人分不出来。

新建会话后：

- 标题格式：`[orch:{runId前8位}/{taskKey}] {taskTitle}`，超过 120 字截断
- 尽力调 `adapter.rename_session(...)` 同步到上游；**失败只记 DEBUG，不阻塞派发**
- 同时写进这个会话的 `session.created` 事件里（见 ②），这样 Core 侧 `chat_sessions.title` 也是这个

### ② 上报时带上 `dispatchId`

Core 已经认 `session.dispatchId`（`backend/app/fleet/chat_ingest.py`，P4-b3a）。

做法**不要用内存表**（重启就丢），改成：

- 编排放发建会话时，把 `dispatchId` / `runId` / `taskKey` 写进该会话的会话元数据（`session.created` 事件的 payload）
- `agent_node/core_ingest.py` 的 `_build_batches` 组装批次头时，从会话元数据里读出 `dispatchId`，放进 `session` 对象
- 元数据读不到（老会话）→ 不带这个字段，Core 按 `chat` 处理

锚点：`agent_node/core_ingest.py` 的 `_build_batches`（`header = {...}` 那几行）与
`agent_node/session_events.py` 的 `core_upload_metadata`（它已经在读 `session.created` 的 title/cwd）。

### ③ 上传器只扫「脏」会话

`EventStore.core_upload_sessions(epoch)` 现在返回**当前 epoch 的全部会话**，每 30 秒对每个会话都跑一遍 `_build_batches`。会话破千后会拖慢。

改成只返回「有未上传内容」的会话：

```sql
-- 伪 SQL：当前 epoch 且满足任一
--   ① 该 (session_id, epoch) 在 core_upload_progress 里没有记录（从没传过）
--   ② head 的最大 seq > core_upload_progress.finished_seq（有新的）
--   ③ 在 core_upload_deletions 里 pending = 1
```

`session_event_heads` 表里有该会话当前 epoch 的最大 seq（见现有 SQL），按它和
`core_upload_progress.finished_seq` 比较即可。**不要**为此新增表或改写入路径。

## 2. 禁止

- ❌ 不改 `backend/**`（Core 侧已定稿）、不改 `src/**`
- ❌ 不改 P1/P2 的上报与回填语义（`_build_batches` 的拆批/游标逻辑不许动）
- ❌ 不在回合结束路径上加同步 HTTP
- ❌ 不删任何会话（编排会话要留作审计）
- ❌ 标题/日志里不出现 prompt 正文
- ❌ 不 commit

## 3. 测试 `agent-node/tests/test_orch_label.py`

1. 编排建会话 → 标题是 `[orch:xxxx/task] …`，超长被截断到 120
2. `rename_session` 抛异常 → 派发仍然成功（不阻塞）
3. 会话元数据带 `dispatchId` → 上报批次头里有 `session.dispatchId`
4. 会话元数据没有 `dispatchId`（老会话）→ 批次头不带该字段
5. `core_upload_sessions` 只返回脏会话：
   - 一个新会话（无进度记录）→ 在列表里
   - 已传完（progress.finished_seq == head 最大 seq）→ 不在列表里
   - 传完后又来新事件 → 重新出现在列表里
   - 有 pending 删除 → 始终在列表里
6. 现有 `test_core_ingest.py`（13 例）与 `test_backfill.py`（15 例）必须仍全绿

## 4. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 改动点
- 标题 / dispatchId / 脏扫描 各一行，带 文件:行号

## 测试
- test_orch_label.py：N passed
- test_core_ingest.py：13 passed（必须）
- test_backfill.py：15 passed（必须）
- agent-node 全量：N passed / N failed

## 与 SPEC 不一致之处
```
