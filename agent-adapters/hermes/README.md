# Studiolo 开发工具：普通 Hermes，会话外不授予执行权

此目录是两份 Skill 和一个仅含七个工具的 stdio MCP 适配器。它**不是**无工具拆任务 planner，不接收 CLI/终端命令、不生成运行任务、不冒用用户登录态。无需第三方 Python 依赖。未配置时 Core 和普通 Hermes 都不会自动开启。

## 部署在独立测试环境

1. 让测试 Core 升级数据库至本分支最新迁移并设置 `STUDIOLO_MODE=core`、`STUDIOLO_DEV_AGENT_TOOLS=true`；工单工具还需要 `STUDIOLO_DEV_INBOX=true`。关闭开关保留数据，严禁把 Local 的 Agent Data Actions 凭证、节点凭证或用户 JWT 配置给桥。
2. 用**人的**已登录会话，在 Core 为已登记、已启用的业务 Agent 签发独立 grant：`POST /api/v1/agent/dev-tools/grants` 请求 `{"agentId":"…","scopes":["ticket:read","ticket:create","ticket:note","workspace:graph:read","workspace:receipt:read","workspace:draft:write"],"devWorkspaceIds":["…"],"expiresInDays":30}`。只选择需要的权限；工单范围是当前个人空间。工作区权限必须列举具体的**开发工作区 ID**，没有通配授权。草稿中引用工单需 `ticket:read`。令牌仅首次响应展示，30 天默认，最长 90 天。用户可 GET 同路径查看授权、`DELETE /grants/{id}` 撤销、`GET /grants/{id}/audit` 查看简要操作记录（路径均接在 /api/v1/agent/dev-tools 后）。
3. 给桥准备**仓库外**的固定私有配置文件，内容为 `{"coreUrl":"https://your-core.example","token":"一次显示的独立凭证"}`。POSIX 用专用拥有者和 0600，Windows 给服务账户设专用 ACL；不要写入模型可读的项目目录、普通会话提示、日志、命令行或两份 Skill。除字面回环测试地址外必须 HTTPS；桥不跟随重定向。若 Hermes 能以相同 OS 身份任意读文件或开终端，文件权限本身不能向它保密：请在只启用这些工具的专用普通 Hermes profile 中使用，或把桥隔离到独立 OS 账户/沙箱。不能隔离就不要发布 grant。
4. 在**该普通 Hermes profile**（不是 planner）注册适配器；无需改 Studiolo Node 的 ACP 请求。profile 的 Hermes 版本需启用原生 MCP 支持。在 `config.yaml` 合并（不要覆盖其它配置）：

   ```yaml
   mcp_servers:
     studiolo_dev:
       command: /absolute/path/to/python3
       args: ["-I", "/absolute/path/to/dev_tools_mcp.py", "/outside/workspaces/studiolo-dev.json"]
   ```
   如该 profile 为 ACP 设置了 `platform_toolsets.acp` 允许列表，按该版本文档显式允许此服务器；命名/前缀以 Hermes 实际发现结果为准。把本目录 `skills/` 内两个目录装入该 profile 的 skills 目录，重新启动**隔离验收会话**。工具从 Core 的授权清单读取，不是靠 Markdown 生成。

5. 先确认普通会话能发现授权的工具，试一次建单、写备注和存草稿；用 Windows 人工核对作者、刷新和确认前零派工。最后发起一次人工确认，验证不重复派工且画布/原单引用同一次回执。再撤销 grant，原令牌连重试也应 401。不要把合成工具帧/测试库当作正式 Hermes 模型或生产部署验收。

参考：[Hermes MCP 配置](https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference)、[Hermes ACP 工具集](https://hermes-agent.nousresearch.com/docs/user-guide/features/acp)、[安装 Skill](https://hermes-agent.nousresearch.com/docs/guides/work-with-skills)。

## 原生 Core 契约 v1

- Agent 只用专用 bearer 调 `GET /api/v1/agent/dev-tools/catalog` 或 `POST /api/v1/agent/dev-tools/call/{工具名}`，后者直接接收 JSON 工具参数，没有任意路径/方法参数。读写分别授权；owner/grant 管理不在工具名单里。
- 工单：`ticket_list` / `ticket_get` / `ticket_create` / `ticket_note`。详情只读工单和备注，不泄露其它工作区的回执。工作区：`workspace_graph` / `workspace_receipts`（独立权限、按代、无原始终端/路径）/ `workspace_propose`（版本校验，只追加新草稿节点，不覆盖或删除已有草稿）。列表可通过 MCP `tools/list` 获得与 Core 一致的输入 schema；无工单读权限不会返回图中的 sourceTicketId。
- 所有写操作必须给定合法 UUID `requestKey`；唯一性为租户+Agent+操作+键。同一操作/记录在授权内原样重放，响应只含识别目标所需的 ID 和版本；改内容返回 409。先核对当前 grant、Agent 状态和目标授权，再处理重放。成功写入行为、幂等回执和审计同事务提交；审计不保存正文、提示或令牌。
