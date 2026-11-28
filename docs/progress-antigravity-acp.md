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
| S4 | 额度 + 前后端接入 + 真机冒烟脚本 | `7647043` | 全量 537 passed / 1 既有失败；额度 9 专项；backend 7 passed；`test:fleet` 74；`vue-tsc`+`build` 通过 | ✅ |
| S5 | 真机冒烟 + 全量回归 | 见下 | 真实 `agy acp` 1.5.19 全链路通过 | ✅ |

## 基线（改动前，2026-11-29 01:35）

| 套件 | 结果 |
|---|---|
| `agent-node pytest -q` | 481 passed / **1 failed**（`test_e2e_publish_and_download_against_backend_app`：`agent-node/.venv` 缺 `alembic`，既有失败） |
| `npm run test:fleet` | 74 passed |
| `npx vue-tsc --noEmit` | 通过（无输出） |

日志：`~/.hermes/cache/scratch/studiolo-baseline.log`

## S5 真机验收（2026-11-29 04:40，裸二进制、无 `:8877` 网关）

`scripts/e2e_antigravity_smoke.py`（完整 prompt 模式）真实输出：

| 场景 | 结果 |
|---|---|
| probe | `ready`，1.5.19，capabilities 含 `chat/history/approval/models/session-model/session-effort/context-usage/subscription-quota` |
| 「回复 pong」 | `Accepted` → `TextDelta` → `ContextUsage` → `TokenUsage` → `Completed` |
| 触发 `ls` 审批 | `session/request_permission` risk=high → `allow_once` → 工具完成 → `Completed` |
| 中途停止 | `session/cancel` → `stopReason=cancelled` → `Failed(code="cancelled")` |
| 重启后恢复 | `session/list` 127 条 → `session/load` 重放 → `historyMessages=6` |
| 额度 | `unavailable`（本机地区锁，**预期内**；解析器用 spec 样例单测覆盖，输出 4 个 window 正确） |
| 模型切换 | `set_session_model(gemini-4-carbon)` → 回读 `currentModel=gemini-4-carbon` |
| 档位钳制 | Carbon + `xhigh` → 明确拒绝（该模型上限 high）；Neon + `xhigh` → 回读 `xhigh` |
| 上下文/用量 | `ContextUsage usedTokens=9915 capacity=1048576 source=reported`；`TokenUsage total=9892+0+23=9915`（reasoning 20 单列，符合 spec 公式） |

## 实现要点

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
| 额度 | `read_subscription_quota()` + `parse_quota_payload` | 15s 超时、60s 缓存、手动刷新；`5h`→primary/300、`weekly`→secondary/10080、`monthly`→monthly |
| 配置 | `registry.py` + `config.example.json` | `args/geminiDir/appDataDir/clientInfo/minVersion/quotaCommand/env/dangerouslySkipPermissions` 全部透传 |

## 已知限制（评审确认，不阻塞验收）

1. **「本会话允许」由 daemon 层记忆命令实现**：`daemon.py:766-772` 把界面的 `allow_session` 转成 `allow_once` 并记进 `_session_allowed_commands`，因此 Adapter 的 `allow_always` 分支只在直接调用时可达。与 Hermes 行为一致，不是缺陷。
2. **专用错误码经 daemon 翻译后仍标 `node_execution_error`**：`agy_prompt_too_large` 等码保留在 `message` 前缀（`daemon.py:2152` 的翻译层未改，属跨适配器共享逻辑，留作后续统一）。
3. **额度面板在本机显示 `unavailable`**：`agy -p=/quota` 受地区锁限制；产品默认不接 `:8877` 网关（政策风险更高）。若本机想看额度，只能把 node 配置的 `quotaCommand` 指向 `agyq`，这是个人 override，不写进产品默认。

## 后续（本分支之外）

- 合并：`git merge --ff-only feat/antigravity-acp`（main 今晚全程未动）
- 待办清单里的其他 P0/P1 见 `docs/analysis-remaining-work-2026-11-29.md`
