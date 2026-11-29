# 交付报告 · Antigravity(agy) ACP 适配器

> 日期：2026-11-29（夜间 01:45 → 06:10）
> 分支：`feat/antigravity-acp`（7 个提交）｜`main` 全程未动，仍为 `049bb92`
> 实施：Codex `gpt-6.2-sol` + `model_reasoning_effort=high`（4 个阶段 run，共约 43 万 tokens）
> 验证：riri 逐阶段审 diff、复跑门禁，并做真实 `agy acp` 真机验收

---

## 1. 一句话结论

**做完了。** 原来的 48 行占位适配器（点开必失败）换成了 825 行的 ACP 适配器，在真实 `agy` 1.5.19 上跑通了「对话 / 审批 / 停止 / 重启恢复 / 模型切换 / 档位钳制 / 用量」全链路，不依赖 `:8877` 网关。

## 2. 能力对照

| 能力 | 之前（main） | 现在 |
|---|---|---|
| probe | 只看 `agy --version`，二进制在就报 `ready` → UI 看着可用 | 看 `--version` + `acp --help` + 版本门（<1.5.1 报 error）；**不**做 `initialize`/`session/new` |
| 发消息 | `agy run "<text>"`，agy 没有该子命令 → 必失败 | `agy acp` + `session/prompt`，流式输出正文/思考 |
| 工具 | 无 | `tool_call` / `tool_call_update`，含 kind、input、output、diff |
| 审批 | 无 | 逐工具审批（`allow_once` / 本会话 / 拒绝）；`interaction_*` 当提问处理，**永不自动放行** |
| 提问 | 无 | FormRequest → `reply_form` 回 `selected` / `cancelled` |
| 会话 | 无 | `session/new`、`session/list`（命中 `allowed_roots` 过滤）、`session/load` 重放、`session/resume` 回读 |
| 模型 | 无 | 11 个家族；`set_model` 返回 `{}` 后用 `resume` 回读确认 |
| 思考档位 | 无 | `low/medium/high/xhigh`，按模型校验并以回读值回显 |
| 停止 | 无 | `session/cancel` → `stopReason=cancelled` → `Failed(code="cancelled")` |
| todo | 无 | `Run update_steps` → `TodoUpdated`（done→completed） |
| 用量 | 无 | `ContextUsage(used/size)` + `TokenUsage(in/cached/out/reasoning)`，公式 `total = in + cached + out` |
| 额度 | 无 | `agy -p=/quota` 解析 + 主页面板 + 手动刷新（60s 缓存） |
| 错误 | 通用异常 | `agy_missing` / `agy_auth_required` / `agy_version_unsupported` / `agy_prompt_too_large` / `agy_quota_exhausted` / `agy_process_closed` / `agy_error` |
| 崩溃恢复 | 无 | 进程死掉下次 `_ensure_acp` 重建，已加载会话 `resume` 恢复 |

## 3. 真机验收（真实 agy 1.5.19，裸二进制、无网关）

| 场景 | 实际结果 |
|---|---|
| probe | `ready`，1.5.19，capabilities 含 `chat/history/approval/models/session-model/session-effort/context-usage/subscription-quota` |
| 「回复 pong」 | `Accepted → TextDelta → ContextUsage → TokenUsage → Completed`，退出码 0 |
| 触发 `ls` 审批 | `session/request_permission` risk=high → `allow_once` → 工具完成 → `Completed`（allowOnceCount=1） |
| 中途停止 | `session/cancel` → `stopReason=cancelled` → `Failed("cancelled")` |
| 重启后恢复 | `session/list` 127 条 → `session/load` 重放 → `historyMessages=6` |
| 模型切换 | `gemini-4-carbon` → 回读 `currentModel=gemini-4-carbon` |
| 档位钳制 | Carbon + `xhigh` → 明确拒绝；Neon + `xhigh` → 回读 `xhigh`；Neon 默认 `high` |
| 上下文/用量 | `contextUsage used=9915 / capacity=1048576 source=reported`；`TokenUsage 9892+0+23=9915`（reasoning 20 单列） |
| 额度 | `unavailable`（本机地区锁，预期内；解析器用 spec 样例单测覆盖，4 window 正确） |
| 空闲 cancel | 正常返回不崩溃 |
| 未知 sessionId | 立刻 `Failed(agy_error)`，不挂起、不静默成功 |
| `close()` ×2 | 幂等 |
| registry 透传 | 9 个配置项全部到达适配器（实测 `vars(adapter)`） |

## 4. 测试与门禁

| 套件 | 改动前 | 现在 | 说明 |
|---|---|---|---|
| `agent-node pytest -q` | 481 passed / 1 failed | **537 passed / 1 failed** | +56 专项；失败仍是缺 `alembic` 的既有 e2e |
| 新增用例 | — | 56（core 17 / sessions 11 / permissions 19 / quota 9） | 假 ACP server 驱动，不联网 |
| `npm run test:fleet` | 74 | 74 | — |
| backend fleet 4 文件 | — | 36 passed | 改动面覆盖（含新增路由断言） |
| `npx vue-tsc --noEmit` | 通过 | 通过 | — |
| `npm run build` | — | 通过（12.6s） | 仅有 chunk 体积警告 |

## 5. 代码改动（27 文件，+3581 / −63）

| 文件 | 作用 | 规模 |
|---|---|---|
| `agent-node/agent_node/adapters/antigravity.py` | 整体重写：probe/握手/prompt/事件/会话/模型/审批/todo/额度/错误 | 48 → **825** 行 |
| `agent-node/agent_node/adapters/acp_support.py` | 新增纯函数：版本、usage、工具归一、diff、档位解析、额度解析 | 191 行（新） |
| `agent-node/agent_node/adapters/jsonrpc.py` | 共享 stdio JSON-RPC 增加可选 `env` | +3 行（默认继承，不影响 Hermes） |
| `agent-node/agent_node/daemon.py` | 3 处 HermesAdapter 硬编码 → 能力/duck-typing；额度分支支持 `refresh` | +13 / −6 |
| `agent-node/agent_node/adapters/registry.py` | 透传 9 个配置项 | ~8 行 |
| `agent-node/config.example.json` | 补 `antigravity` 配置块 | +12 行 |
| `agent-node/tests/fixtures/fake_agy_acp.py` | 假 ACP server（握手/会话/审批/提问/todo/diff/取消） | 230 行（新） |
| `agent-node/tests/test_antigravity_acp_{core,sessions,permissions,quota}.py` | 56 项专项 | 882 行（新） |
| `backend/app/fleet/routes.py` | 额度 provider Literal + 刷新透传 + 超时 | +10 / −2 |
| `backend/tests/test_fleet_relay_and_blobs.py` | 路由/能力门控断言 | +18 |
| `src/types/fleet.ts`、`src/stores/fleet.ts` | 额度 provider 类型 + 手动刷新 | +4 行 |
| `src/components/ui/SubscriptionQuotaPanel.vue` | Antigravity 额度与状态文案 | +40 / −8 |
| `src/components/chat/providerMeta.ts` | 描述改为 `Antigravity ACP (agy)` | 1 行 |
| `scripts/e2e_antigravity_smoke.py` | 真机冒烟（可 `--skip-prompt` 不花额度） | 215 行（新） |
| `README.md` | 按 spec §8 披露条款与 FAQ 原文 | +7 行 |
| `docs/` | spec（564 行）、夜间计划、4 份阶段 brief、进度索引、待办盘点 | 新 |

## 6. 提交历史

| 提交 | 内容 | 文件/行 |
|---|---|---|
| `6108ff5` | core：probe/握手/prompt 流式/取消/usage + fake fixture | 9 文件 +1861/−33 |
| `7bb9591` | 会话 + 模型/档位（回读确认） | 6 文件 +626/−74 |
| `2f52c17` | 审批/提问/todo/diff/错误码 + daemon 泛化 | 6 文件 +441/−60 |
| `7647043` | 额度 + 前后端接入 + 冒烟脚本 | 17 文件 +612/−32 |
| `0163949` `8a3fe0a` `5c89bee` | 进度索引（含真机证据）、边界检查、待办盘点更新 | 4 文件 +187 |

## 7. 已知限制（不阻塞使用）

1. **额度面板在本机显示 `unavailable`** — `agy -p=/quota` 受地区锁；产品默认不接 `:8877` 网关（政策风险高于收益）。想本机看到额度，可把 node 配置 `quotaCommand` 指向 `agyq`（个人 override，未写进产品默认）。
2. **「本会话允许」由 daemon 记忆命令实现** — `daemon.py:766-772` 把界面 `allow_session` 转成 `allow_once` 并记住命令，Adapter 的 `allow_always` 只在直接调用时可达；与 Hermes 行为一致。
3. **专用错误码经 daemon 翻译层统一成 `node_execution_error`** — 原码保留在 message 前缀；彻底透出需改跨适配器共享层。
4. **backend 全量套件**在无 PostgreSQL 的本机跑 14 分钟未结束（疑似等外部依赖），因此本次只跑与改动相关的 4 个 fleet 测试文件（36 passed）。

## 8. 启用方式

```bash
cd ~/Projects/Nexa-LumaDock
git merge --ff-only feat/antigravity-acp
launchctl kickstart -k gui/$(id -u)/ai.riri.studiolo-agent-node
```

然后在 `/chat` 里选 Antigravity：模型 11 个家族、档位四档、审批卡、停止键、历史恢复都可用。

## 9. 建议的下一步

| 优先级 | 事项 | 量级 |
|---|---|---|
| 高 | Codex/OpenCode 空闲主动消息（087-03/04/05）：目前只有 Hermes 会主动汇报 | 1–2 天 |
| 高 | Outbox 投递看门狗（`sending` 永不超时的兜底） | 1–2 天 |
| 中 | Android 全业务离线（最大一块，14–24 天） | 大 |
| 中 | 发布工程：macOS 公证 + Windows 签名 + 凭据迁系统安全存储 | 5–8 天 + 采购 |
| 低 | 合并后清理 `feat/codex-opencode-native` 分支；46 个 spec 补状态标注 | 0.5 天 |
