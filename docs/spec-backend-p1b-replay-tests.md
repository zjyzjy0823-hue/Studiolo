# SPEC · P1b：让两条"重启换代"测试跟随持久 epoch

> 上一轮（`docs/spec-backend-p1-seq-epoch.md`）已完成并在工作区，**不要重做、不要回退**。
> 本轮只做一件事：把两条仍在模拟旧机制的测试改对，让 `agent-node` 全量套件绿。

---

## 背景（已完成，勿改）

- `EventStore.epoch()` 现在从 SQLite `node_meta` 读取，`bump_epoch(reason)` 换代。
- `_NODE_EPOCH` 模块常量已不再被读取。
- 因此"用 monkeypatch 改 `_NODE_EPOCH` 来模拟节点重启"**已经不再生效**，这是两条测试失败的原因，不是产品回归。

## 失败用例

```
tests/test_session_replay.py::test_node_snapshot_and_event_replay_after_restart
tests/test_session_replay.py::test_session_older_uses_recorded_epoch_after_restart
```

旧写法（在第 121/131 与 347/365 行）：

```python
monkeypatch.setattr("agent_node.session_events._NODE_EPOCH", "epoch-a")
...
monkeypatch.setattr("agent_node.session_events._NODE_EPOCH", "epoch-b")
```

## 本轮要做的

1. 在 `agent-node/agent_node/session_events.py` 的 `EventStore` 上加一个显式缝：

```python
def set_epoch(self, value: str) -> str:
    """Force the persisted epoch (tests, admin recovery). Production code uses bump_epoch()."""
```

要求：写入/覆盖 `node_meta('session_epoch')`，返回写入值；空字符串或非 str 抛 `ValueError`；线程安全复用 `self._connection()`。

2. 改 `agent-node/tests/test_session_replay.py` 里的 4 处 monkeypatch：
   - 第 121、131 行、第 347、365 行
   - 换成 `log.store.set_epoch("epoch-a")` / `set_epoch("epoch-b")`（用该测试里已有的 store 变量；如果作用域拿不到 store，就用 `node._session_event_log.store`）
   - **顺序很重要**：`epoch-a` 必须在产生第一批事件**之前**写入；`epoch-b` 必须在"模拟重启"之后、产生第二批事件之前写入。

3. 不要改这两条测试的任何断言、不要改它们的业务流程——只换"如何设定 epoch"。

## 验收

```bash
cd agent-node
.venv/bin/python -m pytest tests/test_session_replay.py -q      # 必须 29 passed
.venv/bin/python -m pytest tests/ -q                            # 回归：不得出现新的 failed
```

全量里若仍有失败，只有这两类可以接受并写进报告：
- 沙箱不允许绑定 Unix socket / 本地 TCP 端口导致的 error；
- 上一轮已声明的既有失败。

## 明令禁止

- ❌ 不 commit / push / 建分支。
- ❌ 不改上一轮已完成的 `epoch()` / `bump_epoch()` / `max_seq()` / `next_stream_seq` / `SessionStream` 逻辑。
- ❌ 不改 `agent-node/tests/test_agent_node.py`（用户在改）。
- ❌ 不改 `backend/**`、`src/**`、`src-tauri/**`、`docs/**`。
- ❌ 不放宽断言、不 skip 用例来求绿。

## 报告格式

```
## 改动文件
- <path> (+N/-M)

## 测试
- test_session_replay.py：N passed
- agent-node 全量：N passed / N failed（失败的逐个说明原因分类）

## 与 SPEC 不一致之处
- （无则写"无"）
```

额度耗尽时：保留改动，不要 revert，在报告里写清完成到哪一步。
