# SPEC · 两件小事：补回文件读取策略的测试 + 附件预览显式传 sessionKey

> 两个独立小任务，**同一个 run 里顺序做完**，各自验收。
> 交付：不 commit。改完自测，按第 4 节报告。

---

## 任务 1：为 `read_workspace_file` 的凭据/大小策略补测试

### 背景

`agent-node/agent_node/workspace_tools.py` 的 `read_workspace_file` 最近被重写过（未提交的工作区改动），新增了三条行为：

1. 支持**绝对路径**（`Path(raw).expanduser()`，绝对就走绝对，相对才拼 `cwd`）
2. 命中 `is_sensitive_path` 时抛 `PermissionError("敏感凭据文件禁止预览")`（实现见 **新文件** `agent-node/agent_node/media_policy.py`）
3. 二进制超过 **8 MiB** 时不返回 `base64Data`，只给 `truncated: true` 与真实 `sizeBytes`

`agent-node/tests/test_agent_node.py` 里已有 3 条相关测试（绝对路径、>8MiB 二进制、敏感文件），**不要动它们，也不要动那个文件**。

### 要做

**新建** `agent-node/tests/test_workspace_file_policy.py`，只针对上面三条行为 + 策略函数本身写测试。至少覆盖：

| # | 用例 | 期望 |
|---|---|---|
| 1 | `is_sensitive_path(Path('.env'))` | True |
| 2 | `is_sensitive_path(Path('.env.example'))` / `.env.sample` / `.env.template` | **False**（示例文件允许） |
| 3 | `is_sensitive_path(Path('.env.local'))` | True |
| 4 | `secrets/config.json`、`.ssh/id_rsa`、`server.pem`、`app.key` | True |
| 5 | `README.md`、`src/main.py`、`config.json` | False |
| 6 | 相对路径基于 `cwd` 解析 | 返回 `content` 正确 |
| 7 | 绝对路径在 `allowed_roots` 内 | 允许 |
| 8 | 绝对路径在 `allowed_roots` 外 | 抛 `PathOutsideAllowedRootsError` 或 `PermissionError`（按实际行为断言，不要放宽） |
| 9 | 敏感文件即使位于 `allowed_roots` 内 | 抛 `PermissionError`，message 含「敏感凭据文件」 |
| 10 | 文本文件 > 256 KiB | `truncated is True`、`sizeBytes` 为真实大小、`content` 长度 ≤ 256 KiB |
| 11 | 二进制（含 `\x00`）≤ 8 MiB | `isBinary is True`、有 `base64Data`、`mime` 非空 |
| 12 | 二进制 > 8 MiB | `isBinary is True`、`truncated is True`、**无** `base64Data` |
| 13 | `.png` / `.svg` 的 mime 推断 | `image/png` / `image/svg+xml` |
| 14 | `lineCount` | 等于文本行数（空文件为 0） |

要求：

- 每个用例用 `tmp_path` 自建夹具，**不要**读仓库里真实文件。
- 断言必须对着真实行为；若某条（例如符号链接逃逸）行为不确定，**跳过并在文件里写清原因**，不要为了绿而放宽断言。
- 用例名要能读懂在测什么。

### 明令禁止（任务 1）

- ❌ 不改 `agent-node/tests/test_agent_node.py`（一个字节都不许动）
- ❌ 不改 `workspace_tools.py` / `media_policy.py` 的实现
- ❌ 不改 `allowedRoots` / 8 MiB / 敏感路径这三处阈值

---

## 任务 2：附件预览显式传 `sessionKey`，去掉"猜会话"

### 现状

`src/components/chat/InlineAttachmentCard.vue` 有 `sessionKey` prop，但调用 `fleet.fetchInboxPreview(...)` 时没传。于是 store 只能按「节点 + 最匹配的工作区路径」猜是哪个会话——猜错就会读错 `cwd`。

### 要做

1. `src/stores/fleet.ts` 的 `fetchInboxPreview(nodeId, filePath, options)`：在 `options` 里新增可选 `sessionKey?: string`。
   - **传了**：从 `sessionKey`（格式 `nodeId::provider::sessionId`）拆出 provider 与 sessionId，直接用于 `file.read`，**不再走猜测分支**。
   - **没传**：保留现有猜测逻辑（旧调用方仍可用）。
2. `src/components/chat/InlineAttachmentCard.vue`：**只在第 117 行与第 399 行两处调用**里，把已有的 `props.sessionKey` 传进去。
3. `tests/fleet.test.mjs`：追加一条用例——传 `sessionKey` 时，发出的 `file.read` 命令里 `provider`/`sessionId` 等于传入值（不是猜出来的）。

### 明令禁止（任务 2）

- ❌ 不改 `InlineAttachmentCard.vue` 里**除这两行调用之外**的任何内容（该文件有大量未提交改动，不要格式化、不要重排、不要"顺手"改别的）。
- ❌ 不改 `read_workspace_file` 的实现。
- ❌ 不删猜测分支（旧调用方还在用）。
- ❌ 不改别处的 `fetchInboxPreview` 调用。

---

## 3. 测试与验收

```bash
cd agent-node && .venv/bin/python -m pytest tests/test_workspace_file_policy.py tests/test_agent_node.py -q
cd .. && npm run test:fleet && npm run build
```

## 4. 报告格式

```
## 任务 1
- 新文件 <path> (+N)
- 用例数：N（跳过：N，原因：…）

## 任务 2
- <path> (+N/-M)，改动行：117 / 399

## 测试
- agent-node 定向：N passed
- npm run test:fleet：N passed
- npm run build：exit N

## 与 SPEC 不一致之处
- （无则写"无"）
```

## 5. 通用禁止

- ❌ 不 commit / push / 建分支。
- ❌ 不改 `src/stores/fleet.ts`、`InlineAttachmentCard.vue` 里**与本任务无关**的未提交改动。
- ❌ 不放宽任何已有断言求绿。
- ❌ 不新增依赖。

额度耗尽时：保留改动，不要 revert，写清完成到哪一步。
