# D13：通知点击后的尝试定位契约

这是 **Core 只读定位接口**，不是 Android 通知发送或接管功能。复用已登记客户端的独立凭证和现有工作区会话页。默认关闭；隔离验收时显式设置 `STUDIOLO_WORKSPACE_HANDOFF=true`，不会自动为已登记客户端增加读消息权限。

通知定位引用的 v1 格式只有下面四项：

```json
{
  "version": 1,
  "workspaceId": "11111111-1111-4111-8111-111111111111",
  "dispatchId": "22222222-2222-4222-8222-222222222222",
  "workspaceGeneration": 1
}
```

- `workspaceId` 是开发工作区 ID；租户从客户端凭证获取，不从通知获取。`dispatchId` 是该次派工的 ID，不是提供方会话 ID，也不表示「最近一次」。
- 点击后，客户端在自己已配置的 Core 上用已登记设备的凭证作 Authorization 请求头，POST 到 `/api/v1/client/workspace-handoff/resolve`。凭证不放进通知、URL、JSON 或返回值。接口拒绝其他字段、重复键、不合法版本/ID、异常大小和查询参数；不会把错误输入回显。
- Core 在同租户内核对原始派工和工作区代数，只返回 `{"path":"/dev-workspaces?workspace=…&session=…"}`，没有标题、正文、日志、工作树路径或节点信息。这个地址只指向 Studiolo 已有页面；打开后仍用现有用户登录与会话鉴权。旧代有历史则保持原尝试只读，不回退到新工作区或其他尝试。
- 伪造、跨租户、不存在、归属冲突、已删除、代数不匹配的目标统一返回 404，不附备用地址。已撤销或已轮换的设备凭证返回 401。撤销影响此接口，不会撤销另行取得的用户登录态。重复解析不会派工、加载会话正文、发通知、审批或接管终端。

未实现 Android 点击接线、后台/杀进程推送、设备级通知偏好和逐设备授权、真实 Windows ↔ Android 交接。后续接入时只把固定的中性系统文本与上述引用交给通知层，分别验证应用前台、后台、已退出及设备撤销后的点击行为。不要把此接口的测试算作真机推送。

本地回归：`cd backend && python -m pytest -q tests/test_dev_workspace_handoff.py tests/test_client_auth.py tests/test_dev_workspace_sessions.py`。提供 `STUDIOLO_CHAT_RLS_TEST_DATABASE` 为一次性 PostgreSQL（非超级用户、无绕过 RLS 权限）时，也会跑真实 RLS 组。测试用隔离数据库、模拟运行回执和测试账号，不向设备发送通知。
