# D07 · 开发工单：Studiolo 自建来源

入口：侧栏 **协同 → 开发工单**（/dev-inbox）。用户可以创建待处理工单、添加备注、标记已处理、重新打开，在另一浏览器用同一条固定链接 /dev-inbox?ticket=<id> 回到原记录。工单不等同于运行任务；本功能不会提交提示、创建工作树、发送系统通知或触发第三方操作。

## 上线边界

- Core 设置 `STUDIOLO_DEV_INBOX=1` 并重启后开放；默认关闭，旧 Core 或未开放时界面明确提示。关闭不会删除记录。
- 迁移 `0034_dev_inbox` 基于 `0032_workspace_control_lease`，增加工单和有序变更记录两张表。生产回退优先关闭入口并保留数据；降级迁移会删除这两张表，只在空测试库演练，不用作业务数据回滚。
- 仅支持当前用户私人空间的 Studiolo 自建来源，不能自报 GitHub 源、外部身份或租户。外部工单连接、通知、绑定派工及多成员协作不在此切片。正文、备注按纯文本展示，不执行内容。
- 工单详情和变更记录均需同一用户登录。链接仅含标识，不授予读取权。列表只返回摘要；详情和事件分页单独取，响应不进浏览器缓存。

## HTTP 契约

基路径 `/api/v1/fleet/dev/inbox/tickets`。所有路由既校验 Core 模式和开关，也校验用户会话。

| 操作 | 结果 |
|---|---|
| POST 根路径，`requestKey`（UUID），`title`，可选 `description` | 当前空间 + 来源 + 请求键唯一。首次 201；相同内容重放 200，返回同一工单当前状态，不重新打开；改内容碰撞 409。 |
| GET 根路径或 /{id} | 默认待处理，可按 `status=resolved` 查已处理。列表按创建时间和 ID 倒序，`limit` 与 `cursor` 分页。详情直接按原 ID 取，外空间返回 404。 |
| POST /{id}/events | `requestKey`、`expectedRevision`、`kind=note/resolve/reopen`。note 必带备注。并发只有一次可以推进同一版；旧版返回 409。重放相同请求返回**当时的变更回执**，即使工单已再次推进。 |
| GET /{id}/events | 返回最近的变更，按版本倒序；用 `before` 读更早记录。创建版本为 1，首次变更为 2。 |

## 测试

- 在 backend 运行 `python -m pytest -q tests/test_dev_inbox.py`。指定一次性测试数据库的 `STUDIOLO_CHAT_RLS_TEST_DATABASE` 可启用真实双 PostgreSQL 连接并发与 RLS 测试；角色不能是超级用户或绕过 RLS。无 PostgreSQL 只算 SQLite/API 功能测试。
- 浏览器用例：构建 Web 后，在项目根目录运行 `python tests/dev-inbox.browser.py`；需要 Python Playwright、`SMOKE_CHROMIUM`、`PYTHONPATH=backend`、`STUDIOLO_MODE=core`、`STUDIOLO_DEV_INBOX=1`、测试用 JWT 与允许注册。数据库必须是专用本机 `fixture@127.0.0.1/studiolo_test_dev_inbox`。该用例创建测试账号；不面向正式服务。双标签实测陈旧提交、刷新和精确工单，390px 视口仅代表 Web，不是 Android 实机。
