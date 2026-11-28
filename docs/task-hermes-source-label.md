# 任务：修正 Hermes WS 会话来源标签（acp → 正确本地 UI 标签）

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：`~/Projects/Nexa-LumaDock`，分支 `main`，HEAD `5df584c`。
> 背景：Studiolo 的 Hermes 传输早在 2026-11-23 就从 ACP 切到 gateway WebSocket，但 `session.create` 仍把 `source` 写成 `"acp"`，导致 Hermes 会话列表/环境变量显示 acp，且被 Hermes 当成 messaging surface。

## 允许改动

- `agent-node/agent_node/adapters/hermes_ws.py`
- `agent-node/tests/test_hermes_ws.py`
- `docs/spec-hermes-ws-transport.md`（如需补一句说明）

## 明令禁止

- 不改 Hermes 上游代码（`~/.hermes/hermes-agent` 只读参考）。
- 不迁移/改写已有会话的 `source`。
- 不重启 launchd 服务；改完由 riri 重启。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## 证据

- `agent-node/agent_node/adapters/hermes_ws.py:994`：
  ```python
  params = {"cwd": str(path), "source": "acp"}
  ```
- 实际传输：`ws://127.0.0.1:9119/api/ws`（Hermes gateway WS）。
- Hermes 语义（`~/.hermes/hermes-agent/agent/session_source.py`）：
  - `ATTENDED_SOURCES = {"tui", "desktop", "cli", "acp"}`
  - `NON_MESSAGING_SESSION_SURFACES = {"", "api_server", "cli", "codex", "desktop", "gateway", "kanban", "local", "msgraph_webhook", "tool", "tui", "webhook"}`
  - 因此 `acp` 是 attended，但**不在** non-messaging 集合，容易被当成消息平台。
  - `desktop` 同时是 attended + non-messaging，语义最接近 Studiolo 这种本地桌面 UI。
  - 直接写 `studiolo` 不在两个白名单里，会被当成 messaging surface，不要这样做。

## 要求

1. 先分析并确认 `source` 的安全取值：优先 `"desktop"`；如果你发现其他值更合适，必须在汇报中给出 Hermes 源码依据。
2. 把 `session.create` 的 `source` 改为选定值，并在旁边加一行注释说明：
   - Studiolo 是本地桌面级 UI；
   - `acp` 是旧 stdio 适配器遗留标签，WS 迁移后已不成立。
3. 不改 `session.resume`、不改已有会话；只影响新建会话。
4. 补测试：
   - 在 `test_hermes_ws.py` 中捕获 `session.create` 的 params，断言 `source` 不再是 `"acp"`，且等于选定值；
   - 覆盖 canonical / legacy 某一路径即可，不要求两套都加。
5. 检查是否有其他地方把 `source` 当成 `"acp"` 使用（grep `"acp"`），如有必要一并修正，但不要扩大到无关 ACP 适配器。
6. 更新 `docs/spec-hermes-ws-transport.md`：说明 `session.create.source` 的取值和原因（一句话即可）。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_hermes_ws.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 全量应保持 480+ passed。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 选定值 + Hermes 源码依据。
2. 改动文件清单。
3. gates 真实输出摘要。
4. 与 SPEC 不一致/未完成项（文件:行）。
5. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
