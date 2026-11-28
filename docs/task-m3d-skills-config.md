# M3d 任务：Codex / OpenCode Skills + Config 只读面

> 执行者：Codex CLI（`gpt-6.2-sol` + `high`）
> 基线：分支 `feat/codex-opencode-native`，HEAD `3a6a7dd`。
> 目标：把两家原生 skills/config 读取接成 adapter + daemon 只读接口；本阶段不做写入、不做 UI 面板。

## 允许改动

- `agent-node/agent_node/adapters/codex.py`
- `agent-node/agent_node/adapters/opencode.py`
- `agent-node/agent_node/daemon.py`
- `agent-node/tests/test_native_skills_config.py`（新建）
- `agent-node/tests/test_agent_node.py`（如需补 daemon 用例）

## 明令禁止

- 不改前端、backend。
- 不做 config 写入、skills 安装/删除。
- 不新增依赖；不 commit/push；不做无关重构。
- 不改现有断言来“让它过”。

## 现状

- Codex app-server：
  - `skills/list` 参数 `{cwds: string[], forceReload?: bool}`，返回 `{data:[{cwd, skills:[{name, description, path, scope, enabled, pluginId, interface?}], errors?:[]}]}`。
  - `config/read` 参数 `{}`，返回 `{config: {...}, layers?: [...]}`。
- OpenCode：
  - 1.x `GET /skill?directory=` → `[{name, description, location, content}]`。
  - 2.x `GET /api/skill?location[directory]=` → `{location, data:[SkillV2Info]}`。
  - `GET /config?directory=` → `Config`；2.x 也用 `/config`（`/api/config` 在 1.19.6 不存在）。
- daemon 已有 `skills.list`（工作区技能，不是 provider 原生）和 `mcp.list`；没有 provider 原生 skills/config 命令。

## 实现要求

### A. CodexAdapter

```python
async def list_skills(self, *, cwds: list[str] | None = None, force_reload: bool = False) -> list[dict[str, Any]]:
async def read_config(self) -> dict[str, Any] | None:
```

`list_skills`：

1. `proc = await self._ensure_proc()`；
2. `proc.call("skills/list", {"cwds": cwds or [], "forceReload": force_reload}, timeout=15)`；
3. 遍历 `data` 的每个 `{cwd, skills}`：
   - 每个 skill 输出：
     ```python
     {"id": path or f"{cwd}:{name}", "name": name, "title": interface.displayName or name,
      "description": description, "source": scope or "user", "path": path,
      "enabled": bool(enabled), "pluginId": pluginId, "cwd": cwd}
     ```
   - 缺 `name` 跳过；`interface` 非 dict 忽略。
4. 返回扁平列表；空/坏响应 → `[]`；`JsonRpcError(-32601)`/超时 → `[]`。
5. `logger.debug` 记录方法不存在/超时。

`read_config`：

1. `proc.call("config/read", {}, timeout=15)`；
2. 返回 `{"config": result["config"], "layers": result.get("layers", [])}`；
3. 结果非 dict / 缺 config → `None`；`-32601`/超时 → `None`；
4. **不要在这里 redact**，由 daemon 统一脱敏。

### B. OpenCodeAdapter

```python
async def list_skills(self) -> list[dict[str, Any]]:
async def read_config(self) -> dict[str, Any] | None:
```

`list_skills`：

1. `async with self._client()`；`prefix = await self._detect_api_prefix(c)`；
2. endpoint：2.x `f"{serve_url}/api/skill"`；1.x `f"{serve_url}/skill"`；
3. 1.x 无 session，`directory` 用 `getattr(self, "_default_cwd", None)` 或当前配置；有 `serve_url` 的 cwd 解析逻辑就读，没有就不传；
4. `GET`；`_optional_json`；
5. 2.x 取 `data` list；1.x 直接 list；
6. 归一化：
   ```python
   {"id": location or name, "name": name, "title": name,
    "description": description, "source": "user", "path": location,
    "enabled": True, "pluginId": None, "cwd": ""}
   ```
   `content` 不返回（避免大块内容进快照）。
7. 空/HTML/404/405/501 → `[]`；其他 HTTP 错误向上抛。

`read_config`：

1. `GET /config`，带 `directory`（同上）；
2. `_optional_json`；结果 dict → 原样返回（可包 `{"config": data}`？统一返回 config 本身 dict，daemon 包外层）；
3. 非 dict / 404/HTML → `None`。

### C. daemon 只读命令

在 `handle_command` 增加：

```python
elif cmd == "provider.skills.list":
    fn = getattr(adapter, "list_skills", None)
    if fn is None: raise ValueError("当前适配器不支持原生 skills")
    skills = await fn()
    await send_back({"type": "ProviderSkillsSnapshot", "provider": provider, "skills": skills})

elif cmd == "provider.config.read":
    fn = getattr(adapter, "read_config", None)
    if fn is None: raise ValueError("当前适配器不支持原生 config")
    config = await fn()
    if config is None: raise ValueError("上游未返回配置")
    await send_back({"type": "ProviderConfigSnapshot", "provider": provider,
                     "config": _redact_config(config)})
```

`_redact_config(value)` 模块级 helper：

- dict/list 递归；
- key 小写匹配 `api_key` / `apikey` / `token` / `secret` / `password` / `credential` / `authorization` / `cookie` → `"[REDACTED]"`；
- 其他值：str/int/bool/None 原样；其他类型转 `str` 并截断 500 字符；
- 防止循环引用（简单 depth 上限 8）。

注意：`adapter.list_skills` 的签名 Codex 接受 `cwds`/`force_reload`，OpenCode 不接受；daemon 调用**不要传参数**，保持无参。

### D. 测试

新建 `test_native_skills_config.py`：

1. Codex `list_skills`：
   - fake `_ensure_proc`，返回两个 cwd group；断言扁平化、title 取 interface.displayName、缺 name 跳过；
   - `-32601`/超时 → `[]`。
2. Codex `read_config`：
   - 返回 `{config:{model:"x"}, layers:[...]}` → 原样；
   - 缺 config / `-32601` → `None`。
3. OpenCode 1.x `list_skills`：
   - MockTransport `GET /skill` 返回列表 → 归一化；不发 `/api/skill`。
4. OpenCode 2.x `list_skills`：
   - `GET /api/skill` 返回 `{data:[...]}` → 归一化；`content` 不出现。
5. OpenCode `read_config`：
   - `/config` 返回 dict；HTML/404 → `None`。
6. daemon：
   - fake adapter `list_skills` 返回 1 条；`provider.skills.list` → `ProviderSkillsSnapshot`；
   - fake `read_config` 返回嵌套 `{"apiKey":"sk-xxx","nested":{"token":"t"},"model":"m"}`；`provider.config.read` → 两个 key 都 `[REDACTED]`，`model` 保留；
   - adapter 没有方法 → 错误帧。
7. 不启真实进程/服务。

## Gates

```bash
cd agent-node
.venv/bin/python -m compileall -q agent_node
.venv/bin/python -m pytest tests/test_native_skills_config.py tests/test_agent_node.py -q
../.venv/bin/python -m pytest tests/ -q
```

- 根 `.venv` 全量应保持 352+ passed；若只剩环境失败，标注。
- 不 commit；完成后按 task 文件末尾格式汇报。

## 汇报格式

1. 改动文件清单。
2. gates 真实输出摘要。
3. 与 SPEC 不一致/未完成项（文件:行）。
4. 下一步建议（只列，不执行）。

若额度耗尽：保留工作区改动，写清完成到哪一步、哪些测试跑过、下一步从哪继续，不要 revert。
