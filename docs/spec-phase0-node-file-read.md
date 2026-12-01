# SPEC · Phase 0：把「预览节点文件」从 Core 读盘改为节点读、经 WS 回传

> 类型：安全修复（不是功能）。目标不是"加白名单"，而是**让 Core 进程永远不碰文件系统**。
> 交付：不 commit。改完自测，按第 6 节报告。

---

## 1. 要达成的不变量

1. **Core 进程不再因为客户端请求而读取任何本地文件**。
2. 聊天里点节点上的文件，**功能与体验不变**（预览 / 下载都还能用）。
3. `/_debug/client-log` 不再能无限写盘。

## 2. 现状（已核实）

| 事实 | 锚点 |
|---|---|
| 客户端预览走 Core 的 HTTP 接口 | `src/stores/fleet.ts:297-330` `fetchInboxPreview` → `GET /api/v1/fleet/inbox/preview` |
| 该接口在 **Core 宿主机**上按 `path` 读文件 | `backend/app/fleet/routes.py:139-193` |
| 白名单来自**节点 Hello 自报** | `routes.py:631` `node.allowed_roots_json = hello.allowedRoots`；`routes.py:151` 读取它做校验 |
| `roots` 为空时直接 404，非空则只校验"在某个 root 下" | `routes.py:151-163` |
| 节点**已有**读文件能力，且带 allowedRoots + 敏感路径 + 8MB 上限 | `agent-node/agent_node/daemon.py:1590-1603` `cmd == "file.read"` |
| 读文件实现返回二进制 base64 或文本 | `agent-node/agent_node/workspace_tools.py:320-390`，返回 `{path, content, base64Data?, mime, sizeBytes, isBinary, truncated, ...}` |
| 消费方只有一个组件 | `src/components/chat/InlineAttachmentCard.vue:117,399`（props 里有 `sessionKey`、`nodeId`、`workspaceCwd`） |
| `sessionKey` 格式 | `${nodeId}::${provider}::${sessionId}` |
| `/_debug/client-log` 无界追加写盘 | `backend/app/fleet/routes.py:110-117` |

**关键前提**：`read_workspace_file` 已经做了三件正确的事——`ensure_allowed_path`（含 git 仓库根二次校验）、`is_sensitive_path` 拒绝凭据文件、二进制 8MB 上限。所以节点侧不需要新增安全逻辑，只需要**把这条通路接到客户端**。

## 3. 改动 A：客户端（`src/stores/fleet.ts`）

### A1. 新增按 requestId 等待回包的读文件方法

```ts
async function readNodeFile(
  nodeId: string, provider: string, sessionId: string, path: string, cwd?: string,
): Promise<{ base64Data?: string; content?: string; mime: string; sizeBytes: number; isBinary: boolean; truncated: boolean }>
```

要求：
- 发 `{ type: 'file.read', nodeId, provider, sessionId, path, ...(cwd ? { cwd } : {}) }`，带唯一 `requestId`。
- 用一个**有界**的等待表（`Map<requestId, {resolve, reject, timer}>`），**30 秒超时**，超时 reject 并清理。
- 在现有 `FileContentSnapshot` 处理路径里，先按 `requestId` 命中等待表就 resolve 并 **return**；未命中则走**原来的代码预览逻辑**（不得改变现有行为）。
- 收到 `Failed` / `Error` 且 `requestId` 命中等待表时，reject 并清理。
- 等待表条目数要有上限（如 8），超限直接 reject，避免泄漏。

### A2. 改 `fetchInboxPreview`

- 入参不变，返回 shape 不变（`{ url, blob, mime, sizeBytes, dispose }`），**这样 `InlineAttachmentCard.vue` 一行都不用改**。
- 内部从 `sessionKey` 拆出 `nodeId/provider/sessionId`（已有 `sessionKey` 解析函数就复用；没有就本地拆 `::`）。
- 二进制：`base64Data` → `Uint8Array` → `Blob`；文本：`content` → `TextEncoder`。
- `truncated === true` → 抛错「文件过大，无法预览」（**不要静默给半截文件**）。
- `sizeBytes === 0` 或既无 `base64Data` 又无 `content` → 抛错。
- `download: true` 时同样走节点读取，只是不生成 object URL 而是直接给 Blob。

## 4. 改动 B：Core（`backend/app/fleet/routes.py` + `config.py`）

### B1. `/inbox/preview` 只在 Local 模式保留

- `STUDIOLO_MODE == "core"` 时该路由**直接返回 404**（与"不存在"一致，不暴露实现细节）。
- `local` 模式行为不变（桌面 sidecar 用它读本机文件）。
- 实现位置：路由函数最开头判断 `settings.mode`（`backend/app/config.py:18` 已有 `Literal["local","core"]`）。

### B2. `/_debug/client-log` 加硬上限

- 追加前检查文件大小，超过 **5 MB** 就把当前文件重命名为 `.1`（覆盖旧的 `.1`），再开新文件。
- Core 模式默认**关闭**：新增配置 `STUDIOLO_CLIENT_DEBUG_LOG`（默认 `false`），关闭时返回 404。
- 不要新增"按用户分文件"之类的功能。

## 5. 测试

### 后端（`backend/tests/`）
1. Core 模式：`GET /api/v1/fleet/inbox/preview?...` → **404**。
2. Local 模式：同一请求仍按原逻辑工作（至少 401/200 的行为不变）。
3. `/_debug/client-log`：Core 模式默认 404；打开后写入超过上限会轮转（可把上限做成可注入参数，便于测试）。

### 节点（`agent-node/tests/`）
4. `file.read` 对敏感路径（如 `.env`、`id_rsa`）抛 `PermissionError`（若已有用例则复用，不重复写）。
5. 超过 8MB 的二进制文件返回 `truncated: true` 且**不带** `base64Data`。

### 前端（`tests/`）
6. `readNodeFile`：收到匹配 `requestId` 的 `FileContentSnapshot` 能 resolve；超时能 reject 且等待表被清空；收到 `Failed` 能 reject。
7. `fetchInboxPreview` 在 `truncated` 时抛错。

## 6. 验收与报告

```bash
cd agent-node && .venv/bin/python -m pytest tests/ -q
cd ../backend && python -m pytest -q
cd .. && npm run test:fleet && npm run build
```

报告格式：

```
## 改动文件
- <path> (+N/-M)

## 三处改动位置
- A1/A2: 文件:行号
- B1: 文件:行号
- B2: 文件:行号

## 测试
- backend：N passed
- agent-node：N passed
- npm run test:fleet：N passed
- npm run build：exit N

## 与 SPEC 不一致之处
- （无则写"无"）
```

## 7. 明令禁止

- ❌ 不 commit / push / 建分支。
- ❌ 不改 `InlineAttachmentCard.vue` 的 props 契约与调用方式。
- ❌ 不改 `read_workspace_file` 的 allowedRoots / 敏感路径 / 8MB 上限逻辑。
- ❌ 不删除、不改名 `FileContentSnapshot`（代码预览面板在用）。
- ❌ 不改 `src/stores/fleet.ts` 里已有的未提交改动（该文件有用户 WIP，改动区域不重叠，不要格式化、不要重排）。
- ❌ 不放宽任何已有断言来求绿。
- ❌ 不给 `/inbox/preview` 加"白名单可配置"——那是换一种信任方式，不是本次目标。

额度耗尽时：保留改动，不要 revert，写清完成到哪一步。
