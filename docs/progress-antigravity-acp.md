# Antigravity（agy）ACP 适配器 · 进度索引

> 分支：`feat/antigravity-acp`（从 `main @ 049bb92` 切出）
> 规格：`docs/spec-antigravity-acp.md`｜夜间计划：`docs/plan-antigravity-acp-night.md`
> 口径：阶段只有在「代码 + 测试 + 真实协议探针」都过后才标 ✅

## 阶段总表

| 阶段 | 内容 | 提交 | 门禁 | 状态 |
|---|---|---|---|---|
| S1 | 骨架 + probe + 握手 + prompt 流式 + 取消 + usage + fake ACP fixture | `6108ff5` | 17 专项；全量 498 passed / 1 既有失败 | ✅ |
| S2 | 会话（list/load/resume/history）+ 模型/思考档位 | `7bb9591` | 28 专项；全量 509 passed / 1 既有失败 | ✅ |
| S3 | 权限/提问/todo/diff/错误 + daemon 泛化 | `2f52c17` | 19 专项；全量 528 passed / 1 既有失败；`test:fleet` 74 | ✅ |
| S4 | 额度 + 前后端接入 + 真机冒烟脚本 | 进行中 | — | 🚧 |
| S5 | 真机冒烟 + 全量回归 | — | — | ⬜ |

## 基线（改动前，2026-11-29 01:35）

| 套件 | 结果 |
|---|---|
| `agent-node pytest -q` | 481 passed / **1 failed**（`test_e2e_publish_and_download_against_backend_app`：`agent-node/.venv` 缺 `alembic`，既有失败） |
| `npm run test:fleet` | 74 passed |
| `npx vue-tsc --noEmit` | 通过（无输出） |

日志：`~/.hermes/cache/scratch/studiolo-baseline.log`

## 真实协议探针（2026-11-29 01:50，裸二进制、无 `:8877` 网关）

`agy acp`（1.5.19）在本机可用，**不需要网关**：

- `initialize` → `{"name":"Antigravity ACP Server","version":"1.5.19"}`
- `session/new` → 11 个模型家族：`gemini-4-neon / carbon / argon / hydrogen`、`gemini-pro-orchestrator[-neon|-argon]`、`gemini-3.8-flash`、`claude-opus-5-5`、`claude-sonnet-5-5`、`gpt-oss-120b-medium`
- `thought_level`：`low / medium / high / xhigh`；`modes`：`default / accept-edits / auto / plan`
- `session/set_model` 返回 `{}` 但生效（`session/resume` 回读为 `gemini-4-carbon`）
- ⚠️ `thought_level=xhigh` 在 Carbon 上回读为 `high`；Neon 接受 `xhigh` → **实现一律以回读值为准**

## 实现要点（S1–S3 已落地）

| 项 | 落点 | 说明 |
|---|---|---|
| probe 不深初始化 | `antigravity.py` `probe()` | 只看 `--version` + `acp --help`，避免读 keyring/起 MCP |
| 握手不声明写能力 | `initialize.clientCapabilities` | `writeTextFile: False`，否则 agy 会退化成整文件 `client_edit_file`、丢 diff |
| 共享传输复用 | `jsonrpc.py` 增加可选 `env` | 默认 `None` = 继承父进程，不影响 Hermes |
| 128 KiB 保护 | `send_prompt` 前置 | 超限抛 `agy_prompt_too_large`，不发请求 |
| 取消语义 | `stopReason=cancelled` → `Failed(code="cancelled")` | 与 Hermes 一致 |
| 权限 | `session/request_permission` | `allow_once` / `allow_always` / `reject_once`；`interaction_*` 当提问处理，永不自动放行 |
| 未识别 client 请求 | 回 JSON-RPC error | 否则 agy 0% CPU 死等 |
| daemon 泛化 | `daemon.py:1420 / 1469-1470 / 1563-1564` | 能力 + duck-typing；Hermes 的 `isinstance`（662/1052/2298/2320）不动 |

## 已知限制（评审确认，不阻塞验收）

1. **「本会话允许」由 daemon 层记忆命令实现**：`daemon.py:766-772` 把界面的 `allow_session` 转成 `allow_once` 并记进 `_session_allowed_commands`，因此 Adapter 的 `allow_always` 分支只在直接调用时可达。与 Hermes 行为一致，不是缺陷。
2. **专用错误码经 daemon 翻译后仍标 `node_execution_error`**：`agy_prompt_too_large` 等码保留在 `message` 前缀（`daemon.py:2152` 的翻译层未改，属跨适配器共享逻辑，留作后续统一）。
