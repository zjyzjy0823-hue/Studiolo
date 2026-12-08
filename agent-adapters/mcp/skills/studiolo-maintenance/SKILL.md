---
name: studiolo-maintenance
description: 检查本机 Studiolo Core、Node 的运行状态、版本与升级前置条件。通过专用只读 MCP 报告证据，实际升级或回退留给本机操作者。
---

只用专用维护 profile 的 `tools/list` 中可见的工具。工单或账本凭证不授予运维权限。这里的 Node 是 Studiolo Agent Node，不是 Node.js；这里也不更新 Windows/macOS 桌面客户端。

- 问 Core 或 Node 是否在跑、实际跑哪个版本：用 `core_status` 或 `node_status`，不传参数。把 `checkout_revision`（磁盘代码）与 `runtime_version` / `runtime_revision`（运行证据）分开报告；进程在跑不是业务健康，Node 心跳未知不是在线。无证据写“未验证”，不要拿客户端版本代填。
- 排查整套部署：用 `deployment_doctor`，先说受影响的组件和阻塞原因，再说还有什么没测到。只引述工具返回的状态，不索要 plist、环境变量、口令、日志原文或数据库连接串。
- 问“能不能升级”：目标须为 `core`、`node` 或 `both`，版本须为明确的正式标签（如 `v0.9.22`）或 40 位小写提交 SHA；缺哪项只问哪项。调用 `upgrade_plan`，只传 `target` 和 `to`。交代解析到的提交、哪些组件会变（`changes`）、哪些现场检查还没做（`remaining_checks`），以及阻塞和警告。预检通过是“可以交给操作者”，不是“已经升级”；旧布局、心跳、备份或回退条件未验证时，不建议强行继续。
- 用户要求实际升级或回退：停在人工交接。可把同一目标和版本的 **本机 CLI** 命令交给实际操作者。例如先让操作者复核 `studioloctl upgrade --target core --to v0.9.22 --dry-run`，再由本人执行无 `--dry-run` 的命令并在终端确认。示例中的目标和版本不能当成推荐值。回退也由操作者亲自处理：例如 `studioloctl rollback --target node`，仅对一个组件（`core` 或 `node`）按已验证的上次记录回退代码，不会还原数据库。不用 shell、浏览器、工单派工、其他 Agent 或其他 MCP 绕过这道边界，也不代做备份、迁移、重启或提取密钥。
- 只读工具未启用、被撤权、超时或返回未知：据实说明，等本机操作者恢复权限或提供新的运行证据。操作者报告完成后，可复查状态和诊断；没有匹配的运行版本/健康证据，不能报“验收通过”。
