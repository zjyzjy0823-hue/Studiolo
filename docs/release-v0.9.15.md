# Studiolo v0.9.15 — Codex / OpenCode 原生通道

这一版把 Fleet Chat 里的 Codex 和 OpenCode 从“能聊天”推进到“原生接入”：审批、插话、分叉、待办、MCP、技能、账号额度都走官方协议，不再靠 PTY 抓屏或反向代理。

## Codex

- 走官方 `codex app-server`（stdio JSON-RPC），不再用宽泛的 `requestApproval` 通配路由
- 命令/文件/permissions 三类审批按官方响应形状返回；`requestUserInput`、MCP elicitation 不会挂住回合
- 支持 `turn/steer` 运行中插话，绑定当前 turn
- 支持原生 `thread/fork`：尾部消息优先走原生分叉，失败自动回退上下文种子
- 补齐 reasoning、MCP 进度、patch 更新、plan、todo、上下文用量
- 新增 MCP 状态、skills、config、账号、历史用量、额度只读面
- `deployment=commercial/hosted` 时禁止 app-server 订阅认证，probe 直接标记 unavailable

## OpenCode

- 同时兼容 1.x 与 2.x：`/api/info` 200 HTML 也能正确识别，不会再把可用服务判成 unavailable
- 2.x 权限字段修正为 `reply`；权限、question、form 都能正确回传
- 2.x 事件流断流后按 durable history 的 `after` 水位对账，不再一断流就误报失败
- 2.x 事件流直接 500 时，在发送 prompt 前返回 `upstream_error`，不留孤儿回合
- 支持 per-session 模型切换、变体校验、todo 恢复、active context 用量
- 支持 1.x 原生 fork（按 `messageID`），2.x 无直接端点时回退
- 新增 skills、config、provider/auth、托管 serve 状态只读面
- 托管 `opencode serve` 会等 `/provider` 真正就绪再放行，避免启动瞬间 503

## 界面

- 原生分叉：尾部消息走 `session.fork`，中间消息仍用上下文种子
- epoch 模式重连补齐 `pendingForms` / `pendingApprovals` / `todos`
- `prompt.send` 撞上运行中时自动降级为 steer
- 新增只读指标：prompt 耗时、审批数、通知数、断流对账、上游错误

## 安全与边界

- 不读取、不写入、不记录 `~/.codex/auth.json` 或任何 token
- 账号面只返回 type / planType；config 快照递归脱敏
- 不做登录/登出/OAuth 自动化，不碰厂商 ToS 灰区
- Antigravity 仍未接入（账号风险，保持人工使用）

## 验证

- Python 全量：480 passed
- `npm run test:fleet`：74 passed
- `npm run build`：通过
- 真实 E2E：Codex 审批 1 次、OpenCode 审批 1 次；两家原生 fork 均成功

## 分发

- 桌面端更新链路不变
- Android 应用内更新链路不变
- Windows 安装包与 updater `.sig` 已随 Release 上传，`latest.json` 含 `windows-x86_64`
- CI 在 tag 构建后会等 Windows/macOS 产物齐备，再自动生成并上传 `latest.json`
