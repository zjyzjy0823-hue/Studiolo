# 任务 S4 · Antigravity ACP：额度读取 + 前后端接入 + 真机冒烟脚本

## 前置（已完成，别重做）

- S1 `6108ff5`：核心链路 ｜ S2 `7bb9591`：会话 + 模型/档位 ｜ S3：权限/提问/todo/diff/错误 + daemon 泛化（以最新 HEAD 为准）
- **不得回退**：probe 不深初始化、握手不声明 `fs.writeTextFile`、128 KiB 保护、取消 → `cancelled`、模型/档位以回读值为准、`interaction_` 永不自动放行、未识别 client 请求必须回 error

## 必读

1. `docs/spec-antigravity-acp.md` 第 4.2、4.3（capabilities）、4.10、4.11 节
2. `agent-node/agent_node/adapters/registry.py`（43–47 行附近）、`agent-node/config.example.json`
3. `src/components/ui/SubscriptionQuotaPanel.vue`、`src/types/fleet.ts`、`src/components/chat/providerMeta.ts`
4. `backend/app/fleet/routes.py` 里 `subscription-quota` 路由（provider Literal）
5. `scripts/e2e_native_smoke.py`（Codex/OpenCode 的真机冒烟写法，照它的结构）

## 本阶段范围

### 1. 适配器：额度（spec 4.11）

`read_subscription_quota()`：
- 命令 `[quotaCommand or command, "-p=/quota", "--output-format", "json"]`，环境 `AGY_CLI_DISABLE_AUTO_UPDATE=1` + 配置 `env`；**不设置** `CLOUD_CODE_URL`
- 超时 15s；超时/非零/坏 JSON → `{"status":"unavailable","checkedAt":null,"windows":[]}`
- 解析 stdout 最后一个可解析 JSON 行；`status != "SUCCESS"` → `no_data`
- `command.data.groups[].buckets[]` → `window`：`5h`→`primary`/`windowMinutes:300`、`weekly`→`secondary`/`10080`、`monthly`→`monthly`/`null`；`remainingPercent = round(remaining_fraction*100,1)` clamp 0–100；`reset_time` RFC3339 → epoch 秒，`1970-01-01`→`null`；最多 16 个 window
- 60s 内存缓存；无有效 bucket → `no_data`
- `probe().capabilities` 增加 `"subscription-quota"`（否则后端直接返回 `unsupported`）
- **把解析函数拆成 `acp_support.parse_quota_payload(dict) -> dict` 纯函数**，用 spec 4.11 的样例 JSON 写单测（不联网）

### 2. 配置与注册

- `agent-node/config.example.json`：按 spec 4.2 增加 `antigravity` 块（`enabled/command/args/geminiDir/appDataDir/clientInfo/dangerouslySkipPermissions/minVersion/quotaCommand/env`）
- `registry.py`：把上述字段传给 `AntigravityAdapter`（保留现有默认值：`command` 缺省 `agy`）

### 3. 前端 / 后端可见

- `src/types/fleet.ts`：`SubscriptionQuotaProvider = 'codex' | 'opencode' | 'antigravity'`
- `backend/app/fleet/routes.py`：`subscription-quota` 的 provider `Literal` 增加 `"antigravity"`
- `src/components/ui/SubscriptionQuotaPanel.vue`：provider 列表加 Antigravity；状态文案分支：`no_data` →「Antigravity 未返回额度」、`unavailable` →「读取失败，请检查 agy 或地区限制」、`unsupported` →「当前 Agent Node 版本暂不支持」
- `src/components/chat/providerMeta.ts:18`：`shortDesc` 改为 `Antigravity ACP (agy)`
- 不改其他前端页面/组件

### 4. 真机冒烟脚本

新增 `scripts/e2e_antigravity_smoke.py`（结构照 `scripts/e2e_native_smoke.py`），默认走**裸二进制、无网关**（`env -u CLOUD_CODE_URL`），可选 `--command` 覆盖：
1. `probe()` → 打印 status/version/capabilities
2. `open_session` → `send_prompt("回复 pong")` → 断言收到 TextDelta 与 Completed
3. 触发一次工具审批（prompt 让它执行 `ls`）→ 自动 `allow_once` → 断言 ToolCall 完成
4. 中途 `cancel()` → 断言 `Failed(code="cancelled")`
5. `list_sessions` 能看到刚才的会话；`get_history` 能取到消息
6. `read_subscription_quota()` → 打印 status（本机预期 `unavailable`，不算失败）
- 支持 `--skip-prompt`（只跑握手/列表/额度，不花额度）
- 失败时退出码非 0，并把每次 RPC 的关键字段打到日志

## 禁止

1. 不改 `daemon.py`、Core 业务逻辑、其他适配器
2. 不改既有页面布局、不新增路由/页面
3. 不加依赖、不 commit、不改版本号
4. 额度读取失败不得抛异常打断主页

## 门禁

```bash
cd agent-node && .venv/bin/python -m pytest -q
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
python3 scripts/e2e_antigravity_smoke.py --skip-prompt     # 不花额度，必须通过
```

基线：agent-node `1 failed, <S3 后总数> passed`；`test:fleet` 74 passed；`vue-tsc` 与 `build` 必须 0 错误。

## 交付格式

同 S1，另加「额度解析样例的实际输出」与「冒烟脚本 `--skip-prompt` 的真实输出」。
