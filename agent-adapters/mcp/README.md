# Studiolo MCP：一个入口，两套独立授权

用支持 **stdio MCP** 的客户端连接 Studiolo，无需给 Studiolo 再接模型。Python ≥ 3.10，仅用标准库。这是给普通 Agent 会话的工具，不用于无工具 planner。不会启动 HTTP 服务、后台同步、执行终端或唤起别的 Agent。

## 1. 先选择要开放的功能

| 工具组 | 数据和权限在哪里 | 工具（名称不含客户端可能添加的前缀） |
| --- | --- | --- |
| 工单 | Core 专用 grant | `ticket_list` 查找/筛选；`ticket_get` 详情/事件；`ticket_create` 建单；`ticket_note` 备注；`ticket_start` 开始处理；`ticket_defer` 退回待办；`ticket_resolve` 关闭为已解决；`ticket_reopen` 重开；`ticket_set_labels` 替换标签（`[]` 清空） |
| 开发工作区 | 同一 Core grant，须另选具体工作区 ID | `workspace_graph` 查行动图；`workspace_receipts` 查执行回执；`workspace_propose` 追加草稿。不派工、不修改已提交的节点 |
| 账本 | **Local** 上的专用业务 Agent | `ledger_categories_list` 查分类；`ledger_transactions_list` 按月查交易（分批返回）；`ledger_summary_get` 查月度汇总（含历史趋势）；`ledger_transaction_create` 新增一笔收入或支出 |

**只需要记账，就只配 Local；只需要开发工具，就只配 Core。** 即便两者都配置了，给 Core 的工单权限也不等于能访问 Local 账本。工具清单取自当前授权，调用时再次核实。一个服务离线/被撤权，只隐藏该组工具并在 stderr 给出提示；不会把请求交给另一个服务。

- **Core**：开启 `STUDIOLO_MODE=core`、`STUDIOLO_DEV_AGENT_TOOLS=true`；工单需要 `STUDIOLO_DEV_INBOX=true`。按 [Core grant 签发说明](../hermes/README.md) 给已登记的业务 Agent 发 `sdt1_` 凭证。全套工单需要显式选择 `ticket:read`、`ticket:create`、`ticket:note`、`ticket:status:write`、`ticket:labels:write`；不需要哪个就不授哪个。旧 grant 不会自动升级。工作区的读图、读回执、写草稿也分别授予。
- **Local**：在目标 Local 上新建一个专用于 MCP 的 Agent，按需选 `ledger:read` / `ledger:write`，然后为它生成 `na_live_` 凭证。不要给 MCP 提供用户/Node/安装凭证，也不要为了配置 MCP 去轮换已有 OpenClaw 或运行中 Agent 的 token。读写独立，写权限不含读或删除。[Local 授权与审计](../../docs/agent-data-actions.md)
- 本版**没有文件读取工具**，不会用 MCP 的凭证替代共享空间的读密码；也没有直接派工、调用模型、关闭权限检查、任意 URL、原始 RPC 或 shell 工具。开始/关闭工单只是记录状态，不会启动或停止 Agent。

## 2. 安装和配置

将整个 `agent-adapters/mcp/` 放在受信任、模型不可写的位置（不要只复制一个 Python 文件）。在仓库和 Agent 可读工作区**之外**创建私有 UTF-8 JSON 文件。POSIX 只允许文件所有者读写（0600）；Windows 在「属性 → 安全 → 高级」确认仅专用运行账户及受信任管理员有权读取。下面是形状示例，勿将真 token 放进提示词、命令行、Skill、日志或 Git：

```json
{
  "core":  {"url": "https://core.example.org",   "token": "<Core 专用 grant>"},
  "local": {"url": "http://127.0.0.1:17800", "token": "<该 Local 的 Agent token>"}
}
```

不启用的组请直接删掉，不要留空，也不要为两组填同一枚 token。URL 只填对应服务的源（不含路径/账号/query）；除字面回环 IP 可用 HTTP，其余必须 HTTPS。桥忽略代理环境变量，不跟重定向。若另一个工具可用同一系统身份读取这个文件，文件权限本身不能保密：请使用仅开放这些工具的专用 profile 或通过系统账户/沙箱把凭证和项目文件隔开。

在支持 `mcpServers` 的客户端中将以下条目**合并**进现有配置（不同宿主的配置键名可能不同）。`command`、脚本、私有配置均替换成自己的绝对路径；Windows 可写成 `C:/.../python.exe`。宿主每次启动一个子进程，不用自己保持终端开启：

```json
{
  "mcpServers": {
    "studiolo": {
      "command": "/absolute/path/to/python3",
      "args": ["-I", "/absolute/path/to/mcp/studiolo_mcp.py", "/outside/workspaces/studiolo.json"]
    }
  }
}
```

Hermes 已有 `studiolo_dev` 配置、两份开发 Skill、`{"coreUrl":"…","token":"…"}` 老配置都继续可用。保留 `agent-adapters/hermes/` 和 `agent-adapters/mcp/` 为相邻目录；旧脚本现在是兼容入口，不能单独复制到别处。只注册一个入口，避免重复工具。[Hermes YAML 示例](../hermes/README.md)

## 3. 先验读，再按需验写

1. 重启普通客户端会话，让它发现工具（MCP `tools/list`）。只有 `ledger:read` 就应看到三个读工具、看不到记账。没有配置 Core 就不应看到工单。若所有已配置组都不可用，发现会报错，不会返回假成功。
2. 用 `ticket_list` 或 `ledger_categories_list` 验证实际访问，不要只看连接状态。按月查交易必须给 `month`（如 `2026-12`）；每页默认 25、最多 100，可用 `offset` 取下一页。这是**桥侧分批**：Local 先返回该月，原始响应超过 1 MiB 时桥会拒绝，不等于数据库已支持海量交易分页。
3. 需要试写时，在**测试账本/工单**里执行，并记录回执：记账用显式 UUID `actionId`；工单/工作区写调用用 UUID `requestKey`，改已有工单或草稿还要传当前版本。响应丢失只能用**原键 + 原参数**重试。不要换键再次记账；版本冲突先重读。工单关闭是 `resolved` 状态，不是删除。
4. 在原授权处撤销权限，然后重试同一调用，应失败；另一个仍有效的组可以继续工作。重新发现可刷新宿主显示，即使宿主清单过期也不会因此获得权限。

**可选 Skill**只提供使用步骤，不会安装工具或授权：按需安装 [工单](../hermes/skills/studiolo-dev-inbox/SKILL.md)、[工作区](../hermes/skills/studiolo-dev-workspace/SKILL.md)、[账本](skills/studiolo-ledger/SKILL.md)。安装时复制包含 `SKILL.md` 的整个所选目录到客户端支持的 skills 目录，不要覆盖其他技能。

开发验证：从仓库根运行 `python -m pytest -q agent-adapters/mcp/tests`。真实 Core/Local 与标准协议客户端验收见 [隔离集成测试](../../tests/unified-mcp.integration.py)，不要使用生产凭证或数据库。
