# 开发工作区：D05 会话恢复验收

在「开发工作区 → 已登记会话」选中原任务尝试后，页面地址记录工作区 ID 和派工 ID。刷新或在另一浏览器登录同一 Core 后打开这个地址，会读回同一个尝试。它是最近 40 条的只读正文摘录，不是完整聊天视图，更不是重新派工、恢复终端或进程存活证明。

| 条件 | 预期 |
|---|---|
| 当前代、回执齐全、原节点可验证 | 原节点快照；显示派工、工作树、提供方会话和日志游标 |
| 节点离线、不兼容或缺少本地记录 | 只显示准确归属的 Core 历史；没有保留正文则明确提示 |
| 旧代、归档、该任务已有更新尝试或设备撤销 | 原尝试只允许查看 Core 历史；不向节点发读请求 |
| 读取过程中工作区换代或节点换连接 | 丢弃旧响应；重新核对后显示历史或不可用 |
| 来自另一个账号、会话归属冲突、已删除 | 不展示正文，也不会猜测另一条会话 |

Core 使用登记工作区和派工回执确定目标，不接收客户端提供的节点、会话或目录。节点仅在本地派工日志与事件日志都能确认同一个尝试时返回快照。未打开原会话、重发提示或取得交互控制权。D04 控制租约、D08 Handoff、交互终端和真实供应商续聊不在此次范围。

## 本地复验

- 前端：运行 `npm run build` 和 `npm test`。
- Core/Node：使用现有 Python 测试依赖，运行 `pytest backend/tests/test_dev_workspace_sessions.py agent-node/tests/test_orch_workspace_sessions.py`。通过 `STUDIOLO_CHAT_RLS_TEST_DATABASE` 指向一次性本机 PostgreSQL，账号须没有 `BYPASSRLS`，以覆盖 RLS 和 RPC 等待期间的换代。
- 浏览器：`tests/dev-workspace-session.browser.py` 需要本机 Chromium、Playwright、已构建 Web、Core/Node 的 Python 依赖。设置 `SMOKE_CHROMIUM`、测试 JWT、`STUDIOLO_MODE=core`、`ALLOW_REGISTRATION=true`、`STUDIOLO_ORCH_DISPATCH=1`、`STUDIOLO_ORCH_OUTBOX=1`。只接受名为 `studiolo_m2_*` 的本机 PostgreSQL 数据库，账号 `fixture`。在仓库根目录使用 `PYTHONPATH=backend:agent-node` 运行。脚本会写入隔离测试账号和记录，不要连接已使用的数据库。

浏览器用真实 Chromium、Core API/WebSocket、PostgreSQL、Agent Node 回放代码、SQLite 日志和临时 Git 工作树。模型目录 ID、启动回执来源及对话正文是测试数据，不调用模型供应商；390px 是手机视口测试，不是 Windows 或原生 Android 验收。
