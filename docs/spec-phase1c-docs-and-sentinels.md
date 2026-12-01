# SPEC · Phase 1-c：文档纠正 + 哨兵改造 + 端到端验收脚本

> 前置：P1-a（`121ad5c`）、P1-a2（`a4411a6`）、P1-b（节点上传器）都已落地。
> 本轮**不改任何运行时行为**，只做三件事：把说假话的文档改真、把哨兵测试补成两半、把端到端验证固化成脚本。

---

## 1. 文档纠正（现在有 3 处说假话）

Phase 1 上线后 Core 库里真的有聊天正文了，以下描述全部失效：

| 位置 | 现在写的 | 应改为 |
|---|---|---|
| `backend/app/models.py` `class AgentNode` docstring | 「严禁持久化任何聊天正文或模型订阅密钥」 | 说明：节点元数据表本身不含正文；正文由 `chat_*` 表承载，按 `workspace_id` 行级隔离 |
| `backend/app/fleet/hub.py` 顶部注释 | 「零聊天正文持久化」 | 说明：实时中继不落正文；**已完成回合**由节点经 `/ingest/batch` 落 `chat_*` |
| `README.md` 开篇关于「聊天正文与代码不在中心服务器落盘」 | 同上 | 改成准确表述：节点本地是权威；Core 只存**已完成回合的副本**，不存逐帧 delta、不存代码 |

要求：**只改描述，不要动任何代码逻辑、常量、类型**。

## 2. 哨兵测试：拆成两条

现有 `backend/tests/test_fleet_relay_and_blobs.py::test_websocket_relay_idempotency_security_and_zero_persistence`
仍然有效（WS 中继确实不落正文），**不要改它**。新增两条到 `backend/tests/test_chat_sentinels.py`：

### 2.1 `test_relay_path_writes_no_chat_rows`

跑一遍 WS 中继（复用现有夹具/写法），然后断言：`chat_sessions` / `chat_messages` 表里**一行都没有**。
含义：中继和归档是两条路，别哪天顺手在 relay 里插一条。

### 2.2 `test_ingest_rows_are_scoped_and_invisible_without_workspace`（PG-only，SQLite skip）

- 用 A 节点入库一条消息
- 不设 `app.workspace_id` 直接查 `chat_messages` → 0 行
- 设成 A → 1 行；设成 B → 0 行

复用 `test_chat_rls.py` 里已有的 PG 夹具写法（`STUDIOLO_CHAT_RLS_TEST_DATABASE` + 临时 schema）。

## 3. 端到端脚本 `backend/scripts/verify_chat_ingest_e2e.py`

把这次手工验证固化下来，以后每次改 ingest/RLS 都能一条命令复跑：

```bash
python backend/scripts/verify_chat_ingest_e2e.py \
  --node-db ~/.hermes/studiolo-node/session_events.db \
  --core-url https://studiolo.isidel.com \
  --node-token "$STUDIOLO_NODE_TOKEN"        # 或用 --core-db 走进程内 TestClient
```

必须做到：

1. **只读**打开节点事件库（`mode=ro`），不要改真实数据。
2. 挑一个「事件最少且有 `turn.ended`」的会话，用 `agent_node.core_ingest._build_batches` 生成 payload。
3. 用 Core 的 `ChatBatchInput` 校验（跨边界契约）。
4. `--core-url` 模式：真发 POST，打印状态码；`--core-db` 模式：进程内 TestClient（连 PG）。
5. 断言：payload 无 delta、每类 ≤200、messageKey 无重复。
6. 退出码：全通过 0，否则 1。输出中文，每条一行 PASS/FAIL。

**任何令牌只能从参数/环境变量读，不要打印、不要写默认值。**

## 4. 禁止

- ❌ 不改 `agent-node/**`（P1-b 刚定稿）
- ❌ 不改 `src/**`
- ❌ 不改 `test_fleet_relay_and_blobs.py` 里现有的哨兵用例
- ❌ 不动任何运行时行为：不加开关、不改默认值、不改配置结构
- ❌ 不 commit

## 5. 测试

```bash
cd backend && ../.venv/bin/python -m pytest tests/test_chat_sentinels.py tests/test_chat_ingest.py tests/test_chat_rls.py -q
```

- 新文件在 SQLite 下：relay 哨兵通过，PG-only 用例 skip
- 旧的三件套不得回归

## 6. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 文档改了哪几处
- 文件:行号 → 新表述（一句话）

## 测试
- test_chat_sentinels.py：N passed / M skipped
- 回归：test_chat_ingest 18 / test_chat_rls 1 passed 1 skipped

## 脚本
- 用法示例（不含真实令牌）

## 与 SPEC 不一致之处
```
