# 夜间执行计划 · Antigravity(agy) ACP 适配器

> 日期：2026-11-29 01:40 → 07:00（夜间无人值守）
> 依据：`docs/spec-antigravity-acp.md`（v1 规格，已含协议事实与验收）
> 实施者：Codex（`gpt-6.2-sol` + `model_reasoning_effort=high`），额度耗尽/连续两次停滞 → 换 `agyq -p`（`gemini-4-neon` + `effort high`）
> 验证者：riri（不写实现代码，只写 brief、审 diff、跑门禁、跑真机冒烟）

## 0. 工作区与提交规则

- 分支：`feat/antigravity-acp`（从 `main @ 049bb92` 切出），**main 全程不动**
- 每个阶段通过门禁后**由 riri 提交一次**，message 写清阶段；Codex 每次 brief 都带「不要 commit」
- 不 push、不改版本号、不做发版
- 每阶段结束更新 `docs/progress-antigravity-acp.md`（阶段索引表：阶段 / 内容 / 提交 / 验证）

## 1. 阶段与门禁

| 阶段 | 内容 | 产出文件 | 门禁 |
|---|---|---|---|
| S1 | 骨架 + probe + ACP 握手 + `session/new` + `session/prompt` 流式 + 取消 + usage 归一 + 假 ACP server fixture | `adapters/acp_support.py`、`adapters/antigravity.py`、`tests/fixtures/fake_agy_acp.py`、`tests/test_antigravity_acp_core.py` | 新增用例全绿；`agent-node pytest` 无新失败 |
| S2 | 会话（`session/list`、`session/load`、`session/resume`、history 折叠、cwd 白名单过滤）+ 模型/思考档位（解析、`set_model`、`thought_level`、回读、`session_*_fields`）+ `list_models` | `antigravity.py`、`acp_support.py`、`tests/test_antigravity_acp_sessions.py` | 同上 |
| S3 | 权限（`session/request_permission` → 审批卡、`interaction_*` → FormRequest、`fs/read_text_file` 白名单）+ `update_steps`→`TodoUpdated` + 工具 diff detail + 错误映射 + **daemon 去 HermesAdapter 硬编码（3 处，spec 4.9）** | `antigravity.py`、`daemon.py`(仅 4.9 三处)、`tests/test_antigravity_acp_permissions.py` | 同上 + `npm run test:fleet` |
| S4 | `read_subscription_quota()`（`-p=/quota` 解析）+ 前端/后端接入（`providerMeta.ts`、`SubscriptionQuotaPanel.vue`、`types/fleet.ts`、`backend/app/fleet/routes.py` 的 provider Literal）+ 真机冒烟脚本 `scripts/e2e_antigravity_smoke.py` | 见 spec 4.10/4.11 | `vue-tsc --noEmit`、`test:fleet`、`build` |
| S5 | riri 验收：全量门禁 + 真实 `agy acp` 冒烟（握手/一次对话/一次审批/停止/额度）+ 回归 + 提交 + 汇报 | `docs/progress-antigravity-acp.md`、`docs/release-note-draft` 不写 | 见 spec 第 6 节 |

## 2. 每个 Codex run 的固定约束（写进每份 brief）

1. 只读 `docs/spec-antigravity-acp.md` 作为唯一规格；与本文件冲突时以 spec 为准
2. 不改 `adapters/hermes.py` / `hermes_ws.py` / Core / 前端业务页（S4 指定文件除外）
3. 不加新依赖（stdlib + 现有 `asyncio` / `websockets`）
4. 不 commit、不 push、不改版本号
5. 结束后必须输出：改动文件清单（含 `文件:行`）、跑过的命令与真实输出摘要、**与 SPEC 不一致处**
6. 若额度耗尽/无法继续：保留已完成改动，写清停在哪一步、下一步从哪继续

## 3. 门禁命令（riri 亲自复跑，不采信自述）

```bash
cd ~/Projects/Nexa-LumaDock/agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
```

基线（改动前，2026-11-29 01:35 采集）记录在 `~/.hermes/cache/scratch/studiolo-baseline.log`，用于区分「既有失败」与「新回归」。

## 4. 真实冒烟（S5，必须真跑）

1. **裸二进制、无网关**：`env -u CLOUD_CODE_URL ~/.local/share/agy/1.5.16/agy acp` → 证明产品默认路径不依赖 `:8877`
2. 用户 PATH 上的 `agy`（带网关包装）也跑一遍，记录差异
3. 场景：握手 → 新建会话 → 「回复 pong」流式 → 跑一条 `ls` 触发审批（允许/拒绝各一次）→ 写文件看 diff → 中途停止 → `session/list` 恢复历史 → `-p=/quota` 读额度
4. 额度读取在 JY 这台机器上预期 `unavailable`（地区锁），记录为「预期内」，不作为失败

## 5. 失败与切换规则

| 情况 | 动作 |
|---|---|
| Codex 额度耗尽（退出 1，日志 `You've hit your usage limit`） | 当前改动提交到 `wip/antigravity-<stage>`，写「已完成，别重做」续跑 brief 交 `agyq -p`（`gemini-4-neon --effort high`） |
| Codex 同一阶段连续两次产出不可用 diff | 换 `agyq -p`，同一份 brief 加「已完成部分保留」 |
| 真机冒烟 ACP 静默挂住（spec 已知） | riri 用 `scripts/agy_acp_probe.py` 分层定位；Adapter 侧必须有超时，不允许无限等 |
| 门禁出现既有失败之外的红色 | 回滚该阶段提交，缩小 brief 重跑；不带着红门禁进下一阶段 |

## 6. 里程碑（早上 08:00 前）

- **必须**：S1+S2+S3 完成且门禁绿 → 适配器核心可用（聊天、会话、审批、todo、错误）
- **应当**：S4 完成（额度 + 前端可见）
- **加分**：S5 真机冒烟通过，`docs/progress-antigravity-acp.md` 有完整阶段表与真实输出
- **失败也要有的**：能说清「做到第几步 / 卡在哪 / 卡在哪一行」，并在 `wip/` 分支保留现场
