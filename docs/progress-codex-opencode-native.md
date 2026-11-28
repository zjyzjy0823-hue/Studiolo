# Codex / OpenCode 原生通道进度索引

> 分支：`feat/codex-opencode-native`
> 口径：一个阶段只有在「代码 + 测试 + 真机/真实协议探针」都通过后才标 ✅。
> 规格：`docs/spec-codex-opencode-native.md`；清单：`docs/inventory-codex-opencode-native.md`；勾选：`docs/checklist-codex-opencode-native.md`。

## 阶段总表

| 阶段 | 内容 | 提交 | 验证 | 状态 |
|---|---|---|---|---|
| M0 | 规格 + 全量接口清单 + 实施清单 | `0a97f6b` | 文档审阅；110/10/87/162 计数 | ✅ |
| M1-任务书 | M1 适配器正确性 brief | `a40ed60` | Codex 按 brief 执行 | ✅ |
| M1a | Codex/OpenCode P0 正确性 + Phase 0 契约快照 | `22419c6` | 51 定向测试通过；全量 244 passed / 1 pre-existing；真实 OpenCode 1.19.6 probe 通过 | ✅ |
| M1b | Pending form 回放 + 快照后重挂 + 前端对账 | `8878f73` | Python 249 passed / 1 pre-existing；`test:fleet` 69 passed；`npm run build` 通过 | ✅（epoch 模式待补） |
| M2a | Codex steer + initialize 超时/版本门 | `0adba4e` | 定向 101 passed / 1 pre-existing；全量 264 passed / 1 pre-existing | ✅ |
| M2b | Codex reasoning/MCP progress/patchUpdated | `f1b7fdc` | 定向 26 passed / 1 pre-existing；全量 275 passed / 1 pre-existing | ✅ |
| M2c | OpenCode todo 恢复 + active context 用量 | `29491b9` | Python 297 passed / 1 pre-existing；`test:fleet` 71 passed；build 通过 | ✅ |
| M2d | OpenCode 2.x 会话模型切换 + 变体校验 | `f370e19` | 定向 40 passed / 1 pre-existing；全量 307 passed / 1 pre-existing | ✅ |
| M2e | OpenCode v2 断流 durable history 对账 | `f80a1c1` | 定向 27 passed / 1 pre-existing；全量 319 passed / 1 pre-existing | ✅ |
| M3a | Codex MCP 只读状态 | `b1a85e3` | 根 `.venv` 全量 331 passed；`mcp` capability 已声明 | ✅ |
| M3b | Codex/OpenCode 原生 fork 接口 | `f85702d` | 定向 36 passed；根 `.venv` 全量 352 passed | ✅ |
| M3c | 前端切换原生 fork（失败回退上下文种子） | `3aa9c1d` | `test:fleet` 73 passed；build 通过 | ✅ |
| M3d | Skills/Config 只读面（两 provider） | `dbf48d9` | 定向 46 passed；根 `.venv` 全量 383 passed | ✅ |
| M3e | 账号/用量/认证/托管服务只读面 | `3169ed0` | 定向 61 passed；根 `.venv` 全量 429 passed | ✅ |
| M4a | 真实 E2E 冒烟 + 托管启动就绪 | `0fe4b0b` | 真实审批 Codex 1 / OpenCode 1；全量 436 passed | ✅ |
| M4b | 政策开关 + chaos 回归 | `96e59a9` | 定向 21 passed；根 `.venv` 全量 457 passed | ✅ |
| M4b2 | 指标/耗时/脱敏日志 | `5094993` | 定向 22 passed；根 `.venv` 全量 470 passed | ✅ |
| M4c | epoch 表单/todo + 忙时 steer | `5302483` | `test:fleet` 74 passed；build 通过；全量 480 passed | ✅ |
| M4d | 发布检查 | `v0.9.15` | 已发布；480 Python / 74 fleet / build / 真实 E2E | ✅ |
| M4d2 | Windows updater CI | `9914027` | `.exe.sig` 上传；tag 自动生成含 `windows-x86_64` 的 latest.json | ✅ |

---

## M1a 实际落地

### Codex

| 项 | 状态 | 说明 |
|---|---|---|
| 精确 server request 路由 | ✅ | `codex_server_requests.py`；删除 `"requestApproval" in method` 通配 |
| command/file 审批 | ✅ | `accept` / `acceptForSession` / `decline` / `cancel` |
| permissions 审批 | ✅ | `{permissions, scope}`；拒绝时 `{}` + `turn` |
| requestUserInput | ✅（无 UI 通道） | 回空 answers，不挂起；表单 UI 仍属 M1b/M2 |
| MCP elicitation | ✅（无 UI 通道） | 回 `decline`，不挂起 |
| item/tool/call | ✅（未启用） | 回 `success: false` |
| legacy applyPatch/execCommand | ✅ | `approved` / `approved_for_session` / `abort` / `{denied:{rejection}}` |
| 未知阻塞请求 | ✅ | `-32601`；非阻塞返回 None |
| serverRequest/resolved | ✅ | 取消对应 server-request task；不挂 pending |
| error / willRetry | ✅ | 记录 `last_error`；failed turn 用它作为 message |
| turn/started / thread/status/changed | 🟡 | 记录/忽略，不重复建 turn；UI 状态事件留给 M2 |
| initialize 超时/版本门 | ⬜ | M2 |

### OpenCode

| 项 | 状态 | 说明 |
|---|---|---|
| permission `reply` 字段 | ✅ | v1 `/permission/{id}/reply`，v2 `/api/session/{id}/permission/{id}/reply` |
| permission 描述 | ✅ | v1 `permission+patterns`；v2 `action+resources` |
| 代际探测 | ✅ | `/api/info` JSON/404/HTML + `/global/health` + `/api/health` |
| 真实 1.19.6 形状 | ✅ | `/api/info` 返回 200 HTML，`/global/health` 返回 `{healthy,version:1.19.6}` → `opencode-1.x` |
| v1 question | ✅ | `question.asked` → `FormRequest`；`/question/{id}/reply|reject` |
| v2 form | 🟡 | 现有 `/form/...` 路径保留；global session 支持；取消按 `/doc` 选 DELETE/reject |
| HTML 200 守卫 | ✅ | rename/delete/reply_form/quota 不再静默成功 |
| delete 404/204 | ✅ | 已删除/无内容都视为成功 |
| 可测试性 | ✅ | `transport` 注入，MockTransport 离线测试 |
| SSE 水位/重连 | ⬜ | M2 |
| 2.x managed service / auth | ⬜ | M3 |

### M1b 落地（pending form）

| 项 | 状态 | 说明 |
|---|---|---|
| daemon 记录 pending form | ✅ | `_pending_form_events`，按 provider/session/form 隔离 |
| `session.subscribe` 回放 | ✅ | `SessionStreamReplay.pendingForms` |
| `form.reply` 清理 | ✅ | 成功/失败都清 pending；会话删除清理 |
| 前端回放对账 | ✅ | `refreshForms` dismiss 失效表单 |
| 快照后重挂 | ✅ | `reapplyPendingForms` 挂到最后一条 assistant 或新建空 assistant |
| 重复回放去重 | ✅ | 同一 formId 不重复生成卡片/通知 |
| epoch 模式 | ⬜ | HTTP 快照路径仍缺 `pendingForms` |

### M2a 落地（Codex steer）

| 项 | 状态 | 说明 |
|---|---|---|
| `turn/steer` | ✅ | 运行中插话；`expectedTurnId` 绑定当前 turn |
| `steer` capability | ✅ | probe 广告；前端/outbox 自动启用 |
| daemon `prompt.steer` | ✅ | Codex 本地 active 可插话；非本地仍只允许 Hermes 外部 |
| initialize 30s 超时 | ✅ | 超时 stop + 清空 proc，下次重试 |
| `Already initialized` | ✅ | 当成功处理 |
| 版本门 | ✅ | `<0.149.0` → unavailable |
| `prompt.send` 忙时降级 | 🟡 | 并发守卫会先返回 Failed；前端已走 `prompt.steer`，老客户端路径未改 |

### M2b 落地（Codex 事件）

| 项 | 状态 | 说明 |
|---|---|---|
| reasoning summary/text | ✅ | 同一 item 二选一；先到 channel 的所有 chunk 都发 |
| MCP progress | ✅ | `item/mcpToolCall/progress` → `ToolCallUpdate` running + deltaOutput |
| patchUpdated | ✅ | `fileChange/patchUpdated` → `DiffSnapshot`（path/status/additions/deletions/patch） |
| plan delta | 🟡 | experimental，仅 debug；`turn/plan/updated` 仍是完整计划来源 |

### M2c 落地（OpenCode todo/context）

| 项 | 状态 | 说明 |
|---|---|---|
| `get_todo` 1.x | ✅ | `/session/{id}/todo?directory=`，归一化 status/priority/id |
| `get_todo` 2.x | ✅ | 优先 `/api/session/{id}/todo`，非列表/HTML/404 回退 1.x |
| history 首屏 todo | ✅ | `SessionHistory.todos`，分页不带；3s 超时不影响历史 |
| 前端 todo 恢复 | ✅ | 非运行态写入；运行中保留实时 TodoUpdated；空数组清空 |
| active context 用量 | ✅ | 2.x 优先 `/api/session/{id}/context`，失败回退消息历史 |

### M2d 落地（OpenCode model）

| 项 | 状态 | 说明 |
|---|---|---|
| 2.x `set_session_model` | ✅ | `POST /api/session/{id}/model`，返回 `currentModel` |
| 1.x 切模型 | ⬜ | 无直接端点，返回 `None`；prompt body 仍可带 model |
| 模型档位缓存 | ✅ | `list_models()` 合并 `efforts` 到 `_model_efforts` |
| 非法 variant | ✅ | prompt 前抛 `ValueError`，消息含可选档位 |
| 未知模型 | ✅ | 不校验，交服务端判断 |

### M2e 落地（OpenCode 断流对账）

| 项 | 状态 | 说明 |
|---|---|---|
| durable 水位 | ✅ | 记录 `durable.seq`，只在当前 session 事件上更新 |
| 断流对账 | ✅ | 流关闭后 `GET /api/session/{id}/history?after=seq` |
| 终态恢复 | ✅ | succeeded/failed/interrupted 分别恢复 |
| 回退 | ✅ | 对账拿不到终态才报 `stream_closed` |
| 流内终态 | ✅ | 已有终态时不额外请求 history |

### M3a 落地（Codex MCP）

| 项 | 状态 | 说明 |
|---|---|---|
| `mcpServerStatus/list` | ✅ | `detail=full`，10s 超时 |
| 归一化 | ✅ | name/status/tools/error |
| 降级 | ✅ | 方法不存在/超时/坏响应 → `[]` |
| capability | ✅ | `probe()` 声明 `mcp`，前端会发起 `mcp.list` |
| 写操作 | ⬜ | MCP 连接/断开/工具调用仍未接 |

### M3b 落地（原生 fork 接口）

| 项 | 状态 | 说明 |
|---|---|---|
| Codex `thread/fork` | ✅ | 支持 `lastTurnId` / `name` / `excludeTurns` |
| OpenCode 1.x fork | ✅ | `POST /session/{id}/fork`，可选 `messageID` |
| OpenCode 2.x fork | ⬜ | 无直接端点，返回 `None` |
| daemon `session.fork` | ✅ | 返回 `SessionForked`，登记 checkout |
| 前端切换 | ⬜ | 仍走上下文种子 fork，下一步接 |
| revert | ⬜ | 本阶段未做，语义复杂 |

### M3c 落地（前端原生 fork）

| 项 | 状态 | 说明 |
|---|---|---|
| 尾部消息原生 fork | ✅ | Codex 用 `lastTurnId`，OpenCode 用 `messageID` |
| 中间消息 | ⬜ | 仍走上下文种子 fork，避免消息 ID 映射不确定 |
| `SessionForked` | ✅ | 与 `SessionOpened` 共用注册流程 |
| 历史 | ✅ | 原生 fork 后拉上游历史，不复制本地伪 ID |
| 回退 | ✅ | 上游 Error/发送失败自动走 `session.open` + context seed |

### M3d 落地（Skills / Config）

| 项 | 状态 | 说明 |
|---|---|---|
| Codex `skills/list` | ✅ | 多 cwd 扁平化，title 取 `interface.displayName` |
| Codex `config/read` | ✅ | 返回 config + layers |
| OpenCode 1.x `/skill` | ✅ | `{name,description,location,content}` 归一化 |
| OpenCode 2.x `/api/skill` | ✅ | `data` 列表归一化 |
| OpenCode `/config` | ✅ | 1.x/2.x 共用 |
| daemon 只读命令 | ✅ | `provider.skills.list` / `provider.config.read` |
| 配置脱敏 | ✅ | 递归 redact token/secret/password/credential 等 |
| 写入/安装 | ⬜ | 本阶段不做 |
| UI 面板 | ⬜ | 只有 daemon 接口，前端未接 |

### M3e 落地（账号 / 服务）

| 项 | 状态 | 说明 |
|---|---|---|
| Codex `account/read` | ✅ | 只返回 type/email/planType/workspaceName |
| Codex `account/usage/read` | ✅ | summary + 最近 90 天 buckets |
| OpenCode `/provider` + `/provider/auth` | ✅ | providers/connected/default/authMethods |
| OpenCode 托管服务状态 | ✅ | serveUrl（去 userinfo/query）、autoStart、managed、pid |
| daemon 命令 | ✅ | `provider.account.read` / `.usage.read` / `.auth.read` / `.service.status` |
| 登录/登出/OAuth | ⬜ | 明确不做，避免碰凭据 |

### M4a 落地（真实 E2E）

| 项 | 状态 | 说明 |
|---|---|---|
| Codex 真实生命周期 | ✅ | open → prompt → fork → history |
| Codex 真实审批 | ✅ | `untrusted` + `read-only` 触发，回调 1 次 |
| OpenCode 真实生命周期 | ✅ | managed serve → session → fork → todo |
| OpenCode 真实审批 | ✅ | `permission: ask` 触发，回调 1 次 |
| 托管启动竞态 | ✅ | 等 `/provider` JSON 再返回 |
| E2E 脚本 | ✅ | `scripts/e2e_native_smoke.py --with-prompts` |

### M4b 落地（政策 / chaos）

| 项 | 状态 | 说明 |
|---|---|---|
| 部署政策 | ✅ | `local/open_source` 才允许 Codex app-server |
| 商业/托管 | ✅ | probe 标记 unavailable |
| 未知 server request | ✅ | 非阻塞返回 None，阻塞抛错 |
| Codex initialize 超时 | ✅ | 停进程、清 `_proc`、抛 RuntimeError |
| OpenCode 事件流 500 | ✅ | 发 prompt 前直接 Failed(`upstream_error`) |
| HTML 200 | ✅ | generation/history/skills/config 均不被误判 |
| 指标/耗时 | ⬜ | 尚未接 metrics |

### M4b2 落地（指标）

| 项 | 状态 | 说明 |
|---|---|---|
| 计数器 | ✅ | prompts/failures/approvals/notifications/permission |
| 耗时 | ✅ | 最近 200 样本，count/avg/p95/max |
| daemon 快照 | ✅ | `provider.metrics.snapshot`，只读 |
| 脱敏 | ✅ | 指标只存数字，不存 token/email/config |

### M4c 落地（epoch / steer）

| 项 | 状态 | 说明 |
|---|---|---|
| epoch 快照 pendingForms | ✅ | 节点本地快照返回并按会话过滤 |
| epoch 快照 pendingApprovals | ✅ | 同上 |
| epoch 快照 todos | ✅ | adapter `get_todo`，3s 超时，失败空数组 |
| 前端恢复 | ✅ | 表单/审批挂回消息，todo 恢复 |
| 空数组清理 | ✅ | 服务端已无 pending 时清旧卡片 |
| 忙时 prompt.send | ✅ | 有 `steer` 自动转插话；无则原错误 |

### 契约与测试

| 项 | 状态 |
|---|---|
| Codex schema 快照 110/10/87 | ✅ `tests/fixtures/codex/protocol.json` |
| OpenCode OpenAPI 162 paths | ✅ `tests/fixtures/opencode/openapi.json` |
| 快照生成脚本 | ✅ `scripts/capture_contracts.py` |
| 定向测试 | ✅ 51 passed |
| 全量测试 | ✅ 244 passed；1 pre-existing failure（`alembic` 缺失，`main` 同样失败） |
| 真实 OpenCode 1.19.6 探针 | ✅ probe/list_models/list_agents/list_sessions 均正常 |

---

## 已知未完成 / 下一步

1. **M1b 收尾**：`epoch` 模式的 HTTP 快照仍缺 `pendingForms` 回放（默认 WS 回放已覆盖）；等有 epoch 快照接口时补。
2. **Codex 真实 server-request E2E**：当前只测纯构造函数；需用真实 app-server 触发一次审批/提问，确认响应被接受。
3. **OpenCode 真实审批 E2E**：1.19.6 上触发一次 permission，确认 `reply` 被接受（需要实际会话）。
4. **M3a**：fork/revert/checkpoint（Codex + OpenCode）。
5. **M3b**：MCP/skills/config（两 provider）。
6. **M3c**：auth/额度面板/2.x managed service。
7. **M4**：chaos/指标/政策/E2E；含 epoch 尾巴和真实 server-request/权限 E2E。

## 已知环境问题（非本次回归）

- `agent-node/.venv` 缺 `alembic`，`test_e2e_publish_and_download_against_backend_app` 在 `main` 上也失败。
- Codex 沙箱内 `test_port_preview.py` 绑定 `127.0.0.1` 会被拒绝；主 agent 在沙箱外复跑通过。
