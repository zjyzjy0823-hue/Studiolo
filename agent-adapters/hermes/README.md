# 普通 Hermes 接入 Studiolo

普通 Hermes 会话可以通过一个 stdio MCP 入口使用已授权的工单、开发工作区和 Local 账本。无工具的拆任务 planner 不变。**已在用旧入口的 profile 不需要改名字或重签 grant。** 当前工具范围、Local 凭证和通用安装步骤见[统一 MCP 指南](../mcp/README.md)。

## Core grant（只用 Local 账本时跳过）

1. 给测试 Core 迁移到本版本（含标签迁移 `0038_dev_ticket_labels`），设置 `STUDIOLO_MODE=core`、`STUDIOLO_DEV_AGENT_TOOLS=true`；工单另需 `STUDIOLO_DEV_INBOX=true`。关闭开关保留数据。普通用户 JWT 只用于人在管理界面签发授权，不能配置给桥。
2. 在**人的已登录会话**中，为已登记且已启用的业务 Agent 签发独立 grant：`POST /api/v1/agent/dev-tools/grants`。以下是覆盖工单全流程与三个工作区工具的示例，实际按需删减；只做工单时去掉工作区 scopes 和 ID：

   ```json
   {
     "agentId": "<业务 Agent UUID>",
     "scopes": ["ticket:read", "ticket:create", "ticket:note", "ticket:status:write", "ticket:labels:write",
                "workspace:graph:read", "workspace:receipt:read", "workspace:draft:write"],
     "devWorkspaceIds": ["<开发工作区 UUID>"],
     "expiresInDays": 30
   }
   ```

   工单范围是当前个人空间。工作区必须列举具体的**开发工作区 ID**，没有通配授权；草稿引用工单还需 `ticket:read`。token 仅首次响应展示，默认 30 天，最长 90 天。已有只读/备注 grant **不会**自动得到关单、重开和标签权限。如需这些功能，为目标 Agent 按所需范围另行签发；确认新 grant 可用后再按需撤销旧 grant。
3. 管理员可用 `GET /api/v1/agent/dev-tools/grants` 查看授权、`DELETE /api/v1/agent/dev-tools/grants/{id}` 撤销、`GET /api/v1/agent/dev-tools/grants/{id}/audit` 查看简要记录。撤销后原令牌连重放也不能使用。管理接口不是 MCP 工具。

## 普通 profile 配置

1. 准备[私有配置文件](../mcp/README.md#2-安装和配置)。只用开发工具时旧格式 `{"coreUrl":"https://your-core.example","token":"<Core 专用凭证>"}` 仍可用。若想加入账本，将 Core 移到新格式的 `core` 项，再写独立的 `local` 项。不可用同一 token 冒充另一组。凭证不写入 Hermes 配置、Skill 或命令行。
2. 将 `agent-adapters/mcp/` **整个目录**放在可信、模型不可改写的位置；要用兼容入口，再把完整 `agent-adapters/hermes/` 放在其旁边（不要只复制旧脚本）。向**普通 profile** 的 `config.yaml` 合并：

   ```yaml
   mcp_servers:
     studiolo_dev:
       command: /absolute/path/to/python3
       args: ["-I", "/absolute/path/to/mcp/studiolo_mcp.py", "/outside/workspaces/studiolo.json"]
   ```

   原来指向 `/absolute/path/to/hermes/dev_tools_mcp.py` 也可以保持不变；**只注册一个入口**。若 profile 使用 `platform_toolsets.acp` 允许列表，按该版本文档允许此服务器。不要改 Studiolo Node 的 ACP 请求。工具名以该会话实际发现为准。
3. 复制本目录 `skills/` 内所需的[工单](skills/studiolo-dev-inbox/SKILL.md)和[工作区](skills/studiolo-dev-workspace/SKILL.md) Skill 目录到 profile 的 skills 目录。使用账本可另装 [账本 Skill](../mcp/skills/studiolo-ledger/SKILL.md)。重启隔离验收会话。Skill 只教用法，不会授予额外权限。
4. 先在测试环境发现工具、查单，用授权范围内的建单、备注、标签和状态迁移检查作者、修订、重放和撤权。读图与查回执分别授权；`workspace_propose` 只追加新草稿，不覆盖旧节点。核对确认前零派工；实际派工要人在 Studiolo 界面另行确认。Core 写调用必须保留原 UUID `requestKey` 和原参数重试。

Core 模块的两条 Agent 路由是 `GET /api/v1/agent/dev-tools/catalog` 和 `POST /api/v1/agent/dev-tools/call/{白名单工具名}`。桥不会向 Core 发送 Local token；不会读取用户登录态、节点凭据、系统文件或原始终端。普通模型与人实际使用的生产 profile、生产数据和生产能力开关，不由上述本地验收自动启用。

参考：[Hermes MCP 配置](https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference)、[Hermes ACP 工具集](https://hermes-agent.nousresearch.com/docs/user-guide/features/acp)、[安装 Skill](https://hermes-agent.nousresearch.com/docs/guides/work-with-skills)。
