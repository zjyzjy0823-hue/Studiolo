# SPEC · Phase 2：历史对话搬进 Core（backfill）

> 前置：Phase 1 已上线（`121ad5c` / `a4411a6` / `b27f64f` / `733bb09`）。
> 现状：daemon 里的上传器**只扫当前 epoch**，所以打开开关前的老对话一条都没上去。
> 本轮交付一个**可重跑、限速、断点续传**的 backfill。

---

## 1. 现场数据（已实测，别再猜）

节点库 `~/.hermes/studiolo-node/session_events.db`：

| 指标 | 值 |
|---|---|
| 会话总数 | 16 |
| `(session_id, epoch)` 组合 | 37 |
| 事件总数 | 514,501 |
| 已完成回合（`turn.ended` + status=completed） | 400 |
| 最大的旧 epoch | 199,519 事件 / 5 会话 / 129 回合 |
| 当前 epoch（daemon 在管） | 2 会话 / 54 回合 |
| 有事件但没有 head 行的会话 | 0（所以按 head 枚举不会漏） |

结论：**量不大（37 组、400 回合），真正要解决的是"把枚举范围从当前 epoch 扩到全部 epoch"+ 别一次打爆**。

## 2. 目标

一条命令把**所有历史 epoch** 的已完成回合搬进 Core：

- 默认跳过当前 epoch（daemon 在管，避免两边抢同一行游标）
- 分批 + 间歇，可随时 Ctrl-C，**再跑一次接着搬**
- 搬过的不会重搬（复用已有的 `core_upload_progress`，它本来就是按 `(session_id, epoch)` 记的）
- 跑完打印一份对账：每个 epoch 搬了多少、跳过多少、还剩多少

## 3. 实现（不要新写一套 payload 逻辑）

### 3.1 复用现有上传器

`agent_node/core_ingest.py` 里的 `CoreIngestUploader` 已经会：组装 payload、拆批、post、认 `ackedSeq`、推进游标。给它加一个显式 epoch 入口，不要复制粘贴：

```python
async def upload_session(self, session_id: str, epoch: str | None = None) -> None:
    # epoch=None → 行为与现在完全一致（取 store.epoch()）
```

内部 `_session_work(session_id, epoch)` 全部改成吃显式 epoch；`_build_batches(store, session_id, epoch)` 已经支持传 epoch，直接用。

### 3.2 枚举全部 (session, epoch)

`EventStore` 新增：

```python
def core_upload_pairs(self) -> list[tuple[str, str, int]]:
    """[(session_id, epoch, last_event_at)]，按 last_event_at 倒序（新→旧）。"""
```

来源：`session_events` 按 `(session_id, epoch)` 分组取 `max(at)`，按 `max(at) DESC` 排序（**先搬最近的，用户先看到有用的历史**）。
跳过在 `core_upload_deletions` 里 pending 的会话。

### 3.3 命令行 `agent-node/agent_node/backfill.py`

```bash
# 看要搬多少，不发请求
python -m agent_node.backfill --dry-run

# 真搬（默认：跳过当前 epoch、每批之间停 200ms）
python -m agent_node.backfill

# 小步试水 / 断点验证
python -m agent_node.backfill --max-batches 20
python -m agent_node.backfill --only-session local-c3552b52
python -m agent_node.backfill --pause-ms 500

# 看进度（不发请求）
python -m agent_node.backfill --status
```

行为要求：

| 要求 | 说明 |
|---|---|
| `--dry-run` | 只枚举 + 打印"每组多少回合、预计几批"，**零请求** |
| `--status` | 读 `core_upload_progress` / `core_upload_state`，按 epoch 打印已搬到的位置 |
| `--max-batches N` | 搬满 N 批就干净退出（退出码 0），用来小步验证 |
| `--pause-ms` | 批间隔，默认 200；设 0 给测试用 |
| `--only-session` | 只处理指定会话（可重复） |
| `--include-current` | 允许把当前 epoch 也搬（默认关；daemon 在跑时别用） |
| Ctrl-C | 立刻停，已提交的进度不回退；再跑从断点继续 |
| 退出码 | 全部成功 0；有批次失败 1；参数错 2 |

日志：**只打计数和 session 短 id**，不打正文、不打令牌、不打 cwd。

### 3.4 限速与顺序

- 按 `core_upload_pairs()` 的倒序（新→旧）处理
- 每组内仍按原来逻辑顺序拆批
- 每批之间 `--pause-ms` 毫秒
- 单批失败：**不要整轮中断**，记一笔、跳过这一组、继续下一组，最后汇总失败列表

## 4. 禁止

- ❌ 不改 `backend/**`（Core 侧一行不动）
- ❌ 不改 daemon 的上传器行为（`run_forever` 里那段照旧，只允许加"显式 epoch"参数这个可选入口）
- ❌ 不改 `src/**`、`tests/fleet.test.mjs`
- ❌ 不新增依赖
- ❌ 不把 delta 写进任何地方
- ❌ 不 commit

## 5. 测试 `agent-node/tests/test_backfill.py`（新文件）

用 `httpx.MockTransport`（沙箱绑不了端口）：

1. `core_upload_pairs()` 覆盖多个 epoch，且按时间倒序
2. 默认跳过当前 epoch；`--include-current` 时才包含
3. 两个 epoch 的会话能各搬各的，`core_upload_progress` 分别前进
4. **重跑幂等**：同一库跑两次，第二次零请求（游标已到头部）
5. `--max-batches 1` 只发 1 批就退出，且游标只推进那一批
6. `--dry-run` 一个请求都不发
7. 某组返回 500 → 该组记失败、其它组照常搬完、退出码 1
8. `--status` 输出里能看到每个 epoch 的位置

## 6. 报告格式

```
## 改动文件
- <path> (+N/-M)

## 命令
- 用法示例（含 --dry-run 的真实输出摘要）

## 测试
- test_backfill.py：N passed
- agent-node 全量：N passed / N failed（失败逐个说明是否既有）

## 与 SPEC 不一致之处
```
