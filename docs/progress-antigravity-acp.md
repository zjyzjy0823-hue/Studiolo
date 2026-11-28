# Antigravity（agy）ACP 适配器 · 进度索引

> 分支：`feat/antigravity-acp`（从 `main @ 049bb92` 切出）
> 规格：`docs/spec-antigravity-acp.md`｜夜间计划：`docs/plan-antigravity-acp-night.md`
> 口径：阶段只有在「代码 + 测试 + 真实协议探针」都过后才标 ✅

## 阶段总表

| 阶段 | 内容 | 提交 | 门禁 | 状态 |
|---|---|---|---|---|
| S1 | 骨架 + probe + 握手 + prompt 流式 + 取消 + usage + fake ACP fixture | — | 待跑 | 🚧 |
| S2 | 会话 + 模型/思考档位 | — | — | ⬜ |
| S3 | 权限 + todo + diff + 错误映射 + daemon 泛化 | — | — | ⬜ |
| S4 | 额度 + 前端/后端接入 + 真机冒烟脚本 | — | — | ⬜ |
| S5 | 真机冒烟 + 全量回归 + 提交 | — | — | ⬜ |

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
- `thought_level` 选项：`low / medium / high / xhigh`；`modes`：`default / accept-edits / auto / plan`
- `session/set_model` 返回 `{}` 但生效（`session/resume` 回读为 `gemini-4-carbon`）
- ⚠️ `thought_level=xhigh` 回读为 `high`（当前模型上限），**实现必须以回读值为准，不能假设设置成功**
