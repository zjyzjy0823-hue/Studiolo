# SPEC · Phase 1-b：节点把已完成的对话批量上传到 Core

> 前置：Phase 1-a 已提交（Core 侧 `POST /api/v1/fleet/ingest/batch` 可用，`121ad5c`）。
> 本轮只做**节点侧**。默认关闭，上线前不影响任何现有行为。

---

## 1. 目标

节点把「已经结束的对话」批量发给 Core，做到：断网可续传、重传不重复、失败不丢、**不拖慢现有聊天**。

## 2. 现状锚点（已核实）

| 东西 | 位置 |
|---|---|
| Core 地址 / 节点令牌 | `agent_node/config.py:43` `core_url`、`:44` `node_token`（`sn_live_` 前缀，`repr=False`） |
| 往 Core 发 HTTP 的现成写法 | `agent_node/hermes_media.py:342-350`（`httpx.AsyncClient(trust_env=False, transport=core_transport)` + `Authorization: Bearer {config.node_token}`） |
| 事件存储 | `agent_node/session_events.py:199 append`、`:261 events_since`、`:362 fold`、`:378 fold_ordered` |
| 事件类型白名单 | `agent_node/session_events.py:40-42` |
| 守护进程 | `agent_node/daemon.py`（lifespan 里起后台任务） |

## 3. 传什么、不传什么

**仅传"已结束回合"的成品数据：**

| 传 | 来源 |
|---|---|
| session 头 | 会话元数据（`externalSessionId` / `provider` / `title` / `cwd` / `headEpoch` / `headNodeSeq` / `lastTurnAt`） |
| turn | 有 `turn.ended` 的回合，`status=completed`，带 usage / startedAt / endedAt |
| user 消息 | `message.user` 原文 |
| assistant 消息 | 该回合所有 `message.assistant.delta` 拼接后的全文；`thought.delta` 拼接成 `thought` |
| tool call | `tool.call.started` + `tool.call.completed` 配对，`outputPreview` 取完成后文本（Core 侧会再截 8KiB） |

**绝不传：** `message.assistant.delta`（逐帧）、`thought.delta`、`terminal.output`、`session.running`、任何逐帧事件。

**本轮不传 checkpoints**（Core 表留着，先空着）。

## 4. 水位表（节点本地 SQLite）

`agent_node/session_events.py` 同一个库里新建：

```sql
CREATE TABLE IF NOT EXISTS core_upload_state (
    session_id TEXT PRIMARY KEY,
    epoch      TEXT NOT NULL,
    acked_seq  INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);
```

- 每次成功上传后把 `acked_seq` 推进到 Core 返回的 `ackedSeq`（**只前进，不回退**）。
- 读取用 `events_since(session_id, epoch, acked_seq)` 拿增量；`node_seq` 沿用事件日志的 `seq`，不要另造编号。
- 节点重启 epoch 会变：`epoch` 字段跟着更新，`acked_seq` 保留（事件 seq 在 P1 里已经跨重启连续）。

## 5. 上传器 `agent_node/core_ingest.py`（新文件）

类 `CoreIngestUploader`，注入 `EventStore`、`core_url`、`node_token`，暴露：

- `async def start()` / `async def stop()`：由 daemon lifespan 调用，内部起一个 asyncio 任务。
- `def notify(session_id: str)`：轻量唤醒（`turn.ended` 落盘后调用），不阻塞调用方。
- 内部循环：`await asyncio.wait_for(self._wake.wait(), timeout=interval)` → 扫一遍所有会话 → 逐个 `upload_session()`。
- 退避：失败后 `1, 2, 4, 8, …` 封顶 300 秒；成功后重置。**同一会话失败三次以上才打 WARNING，日志只出现计数和 session 短 id，绝不打正文。**

`upload_session(session_id)`：

1. 读水位 → `events_since` → 过滤出"该回合已有 `turn.ended`"的事件组。
2. 组装成 Core 的 `ChatBatchInput` JSON（camelCase，字段严格照 P1-a 的 schema，多一个字段就是 422）。
3. 每类列表 ≤200 条，超出拆多批顺序发。
4. `POST {core_url}/api/v1/fleet/ingest/batch`，`Authorization: Bearer {node_token}`，超时 30 秒。
5. 2xx → 推进水位；4xx → 不重试（记 ERROR + 丢弃这一批，避免毒丸卡死队列）；5xx/网络错误 → 保留重试。

**`message_key` 必须确定性**：`f"{turn_id}:{role}:{index}"`，`index` 是该回合内同 role 消息的序号（从 0 起）。同一个回合重传十次都必须生成同样的 key。

## 6. 删除

`session.delete` 之后，立即尝试上传 `deletedSessionIds: [externalSessionId]`（尽力而为，失败就留在队列等下一轮）。Core 里已有墓碑状态，重复删是幂等的。

## 7. 开关

`agent_node/config.py` 新增：

```python
core_ingest_enabled: bool = False      # 默认关
core_ingest_interval_seconds: int = 30
```

配置来源沿用现有机制（看 `config.py` 里其它字段怎么读，别自己发明一套）。
**关的时候**：不建上传任务、不发任何请求、`notify()` 直接 return。

daemon 里接线：`if config.core_ingest_enabled: uploader = CoreIngestUploader(...); await uploader.start()`。

## 8. 禁止

- ❌ 不改 `backend/**`（Core 侧一行都不动）
- ❌ 不改 `src/**`、`src-tauri/**`、`tests/fleet.test.mjs`
- ❌ 不把 delta 写进任何表（Core 或本地都不行）
- ❌ 不在 `turn.ended` 的落盘路径上做同步 HTTP；上传必须 fire-and-forget，`notify()` 要能立刻返回
- ❌ 不改现有 `EventStore` 的写入逻辑、seq 语义、epoch 逻辑
- ❌ 日志里不出现聊天正文、令牌、cwd 原文
- ❌ 不 commit

## 9. 测试 `agent-node/tests/test_core_ingest.py`（新文件）

用 `httpx.MockTransport` 或临时本地 HTTP server（沙箱可能绑不了端口 → 优先 `MockTransport`）：

1. 开关关闭 → 一个请求都不发。
2. 一轮完整对话（user + 若干 delta + turn.ended）→ 生成的 payload 字段正确、delta 不出现。
3. 服务端 500 → 水位不动；下一次成功 → 水位前进到 `ackedSeq`。
4. 同一批重发 → 生成的 `message_key` 与第一次完全一致（确定性）。
5. 250 条消息 → 拆成 2 批、每批 ≤200。
6. 服务端 422 → 不重试、水位不动但记录错误、不无限循环。
7. `session.delete` → payload 带 `deletedSessionIds`。
8. 上传过程中抛异常 → 循环不崩，下一轮继续。

## 10. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 接线点
- daemon.py:行号（start/stop/notify 三处）

## 配置
- 新字段与默认值

## 测试
- test_core_ingest.py：N passed
- agent-node 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
