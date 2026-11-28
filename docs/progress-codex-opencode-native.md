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
| M1b | Interaction store + backend routes + 前端 pending 恢复 | — | 待开工 | ⬜ |
| M2 | Phase 2 核心对等（steer/plan/reasoning/diff/context/SSE 水位/模型） | — | 待开工 | ⬜ |
| M3 | Phase 3 扩展（fork/revert/MCP/skills/config/auth/2.x service） | — | 待开工 | ⬜ |
| M4 | Phase 4 加固（chaos/指标/政策/E2E） | — | 待开工 | ⬜ |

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

1. **M1b**：Interaction store（pending 持久化、`/fleet/interactions`、重复应答幂等、切页面恢复）+ backend 路由 + 前端 badge。
2. **Codex 真实 server-request E2E**：当前只测纯构造函数；需用真实 app-server 触发一次审批/提问，确认响应被接受。
3. **OpenCode 真实审批 E2E**：1.19.6 上触发一次 permission，确认 `reply` 被接受（需要实际会话）。
4. **M2**：Codex steer/plan/reasoning/patch；OpenCode context/history/todo/per-session SSE 水位；模型/审批三元组；initialize 超时/版本门。
5. **M3**：fork/revert/MCP/skills/config/auth/额度面板/2.x service。

## 已知环境问题（非本次回归）

- `agent-node/.venv` 缺 `alembic`，`test_e2e_publish_and_download_against_backend_app` 在 `main` 上也失败。
- Codex 沙箱内 `test_port_preview.py` 绑定 `127.0.0.1` 会被拒绝；主 agent 在沙箱外复跑通过。
