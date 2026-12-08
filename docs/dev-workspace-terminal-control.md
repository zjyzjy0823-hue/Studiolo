# D04 工作区终端：受控 Web 面板与 Linux PTY

在 Web「开发工作区 → 已登记会话」中选中当前代的尝试，可显式取得或释放终端控制。取得控制只尝试接回同一 Linux 终端；没有仍在运行的终端会说明原因，需要再点「打开工作区终端」才启动新进程。**释放控制不等于关闭进程。** 刷新网页、切入历史或网络断开不会重发输入或自动接管。

### 能确认什么

- 两个已登录的浏览器上下文可轮流接管同一个 PTY。服务端只把受控终端的实时输出交给通过鉴权的当前持有连接，旁观连接收不到输出或退出帧。没有有效持有者时丢弃实时字节，不排队、不回放。已在持有期间校验并发往连接的内容不能撤回。
- 可输入一行文字（含中文）、发送方向键/Tab/Esc/Ctrl+C、调整行列；终端标识与输出来自实际 Node 回执。这是带基本控制键的输出视图，**不是完整的全屏 TUI 模拟器**。
- 原 Node 进程未退出时，更换 WebSocket 后可显式取得新租约、重新连接同一 PTY。没有宣称可以恢复被终止的进程、断线输出、Android 系统通知或 Windows ConPTY。D05 的只读摘录仍然独立。

### 边界与兼容性

- 默认关闭；在隔离 Core 使用 `STUDIOLO_WORKSPACE_CONTROL=1` 启用。Core 和 Node 双向协商 `workspace.terminal.private-output.v1`；面板还需要当前 Node 宣布 `workspace.control.v1` 和 `workspace.terminal.attach.v1`。缺少能力不退回旧终端接口。新 Node 不会向不支持点对点私有输出的旧 Core 发送登记终端数据。
- 每个登记工作区只有一个 30 秒租约。显式取得、续租和释放；租约绑定工作区代数、派工、checkout、节点连接、Node 日志 epoch、持有者及已认证的 Fleet WebSocket，而非客户端提供的设备 ID。
- Core 在数据库中递增 fence。每次 Node 操作由当前连接通过一次性许可验权；发出后未确认的输入不会自动复发。切换工作区、Node 日志代数或节点连接后，先前的控制失效。已验权并开始执行的动作不可召回。
- Core 逐帧核验登记身份、租约及节点来源，只投递到一个连接；未知/失效归属或数据库不可用时直接丢弃。受控输出不进入聊天事件、历史回放或日志。普通未登记聊天终端保留原有行为。本协议不授权聊天输入、文件操作、Git 提交或其他工具。Git worktree 不是操作系统沙箱。

### 本地复验

在一次性本机 PostgreSQL 中创建非超级用户、无 `BYPASSRLS` 的 `fixture` 角色及其名下的 `studiolo_m2_*` 空数据库。设置 `STUDIOLO_MODE=core`、`DATABASE_URL=postgresql+psycopg://fixture@127.0.0.1:<port>/<db>`、仅用于此测试的 `JWT_SECRET`、`ALLOW_REGISTRATION=true`、`STUDIOLO_ORCH_DISPATCH=1`、`STUDIOLO_ORCH_OUTBOX=1`。从 `backend/` 运行 `python -m alembic upgrade head`，然后回到仓库根目录：

1. `npm run build`、`npm test`；安装项目现有 Core/Node Python 测试依赖、Playwright 和本机 Chromium。设置 `PYTHONPATH=backend:agent-node`、`SMOKE_CHROMIUM=<本机 Chromium 可执行文件>`。
2. `STUDIOLO_WORKSPACE_CONTROL=1 python tests/dev-workspace-web-terminal.browser.py`：两个 Chromium 上下文（一个 390px），从页面接管同一终端；中文、真实 `stty size`、方向键与 Ctrl+C 的原始字节、旧持有者输入拒绝、旁观者底层 WebSocket 收不到输出、Node 断线重连、浏览器刷新、进程退出后只能显式新开。
3. `STUDIOLO_WORKSPACE_CONTROL=0 python tests/dev-workspace-web-terminal.browser.py`：开关关闭时只读摘录仍可用，不发终端写请求。另跑 `tests/dev-workspace-control.smoke.py`（开关打开）及 `tests/dev-workspace-session.browser.py`，覆盖租约竞争、接管、过期和老代回放。
4. 在相应测试环境运行 `pytest backend/tests/test_dev_workspace_control.py backend/tests/test_dev_workspace_sessions.py agent-node/tests/test_workspace_terminal_guard.py agent-node/tests/test_orch_workspace_sessions.py`，给 `STUDIOLO_CHAT_RLS_TEST_DATABASE` 提供一次性本机 PostgreSQL 连接以实际覆盖 RLS 与并发。功能测试使用真实 Core、WS、PostgreSQL、Linux Node 的控制实现以及真实 Git 和 PTY；派工与供应商事件为合成数据。未访问生产账号或供应商模型。
