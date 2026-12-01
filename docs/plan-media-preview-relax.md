# 放宽附件预览限制（方案 B）实现计划

> 本文档严格为只读分析产物，不改动任何业务代码。所有现状断言均附仓库 `文件:行号` 依据。
> 目标范围：落实 `docs/brief-media-preview-plan.md` 定义的方案 B——允许预览 `allowedRoots` 内任意合法路径、扩展类型覆盖、提升上限至 50 MiB、明确前端内联渲染与降级下载边界，同时补齐安全、CSP 与测试缺口。

---

## 0. 现状复验与勘误

对照 `docs/brief-media-preview-plan.md` 中的现状描述逐条复验代码，发现 **4 处行号或架构细节需要纠偏/补充**，它们直接决定方案 B 的改动范围与安全底线：

| 项 | Brief 描述 | 代码实证与纠偏 | 依据（`文件:行号`） |
|---|---|---|---|
| 1 | `routes.py:120-160` `inbox_preview` 要求在 `.studiolo-inbox` 且在 `allowedRoots` 内、≤ 20MB | ① 实际范围是 `:120-172`（常量 `120-125`，函数 `128-172`，扩展名校验在 `164-166`，`FileResponse` 在 `168-172`）。<br>② **高危隐性逻辑**：`if roots:` 仅在节点已上报 `allowed_roots_json` 时才校验白名单，**未上报（空列表）时直接跳过 `allowedRoots` 校验**；若直接移除 `.studiolo-inbox` 条件而不强判 `roots` 非空，会演变为全盘任意文件读取。<br>③ **大小校验早于 `allowedRoots` 校验**：先判 `> 20 MiB` 报 400（`149-150`），后判 `allowedRoots` 报 404（`152-163`），存在越界文件存在性侧信道。<br>④ 该接口在 Core/本地后端宿主机直接 `Path(path).resolve(strict=True)` 读盘（`144`），仅同机节点（如 Mac Core + 本机 agent-node，`deploy/mac-core/com.studiolo.core.plist:8`）生效，异机节点返回 404（见 `docs/spec-inbox-preview.md:83`）。 | `backend/app/fleet/routes.py:120-172`<br>`deploy/mac-core/com.studiolo.core.plist:8`<br>`docs/spec-inbox-preview.md:83` |
| 2 | `media.py:22-30` `PREVIEW_TYPES` 只有 6 种图片，其余 415 | ① `PREVIEW_TYPES` 位于 `:24`（`image/png`, `image/jpeg`, `image/gif`, `image/webp`, `image/avif`, `image/bmp`，不含 `svg`/`heic`）；415 映射 `media_preview_unsupported` 在 `:33`，拦截在 `:190-191`、`:280-281`、`:301-302`。<br>② **中继上限现状是 32 MiB 而非 20 MiB**：Core 配置硬上限 `<= 32 * 1024 * 1024`，节点侧默认也是 `32 * 1024 * 1024`，AList 外链分流阈值默认也是 `32 * 1024 * 1024`。<br>③ **无效传输浪费**：中继分支在 `accept_bytes()` 先收完整份文件写 `TemporaryFile`，到 `issue()` 才判 415。 | `backend/app/fleet/media.py:24,33,190-191,214-255,280-281,301-302`<br>`backend/app/config.py:30,87,90-91`<br>`agent-node/agent_node/config.py:37,138`<br>`agent-node/agent_node/alist_publish.py:24` |
| 3 | `hermes_media.py:163-200` `open_session_file` 校验路径与 `max_bytes` | 精确行号 `:162-199`。补充两项关键行为：<br>① 进入 `open_session_file` 前还有**会话归属白名单校验**（`263-283`）：仅允许正文 `MEDIA:/@file:/@image:` 指令（`25-28,52-56`）或「本会话 `write/create/save/export` 工具写过且正文点名」（`31-34,59-81,93-159`）的文件，否则 403。<br>② 配置了 AList 时 `open_limit=None`（`286-287`），`size > threshold_bytes` 走外链直出，仅未走外链或发布失败时才在 `321-322` 按 `relay_limit = min(limit, settings.max_bytes)` 报 `media_too_large`。 | `agent-node/agent_node/hermes_media.py:25-34,52-81,93-199,263-322` |
| 4 | 前端 `src/stores/fleet.ts:292` 走 `/api/v1/fleet/inbox/preview` | **最核心的根因纠偏**：`fetchInboxPreview`（`src/stores/fleet.ts:289-297`）**全仓唯一调用点是 `AgentChatThread.vue:2383`**，且仅用于用户消息末尾 `[附带文件]` 里的**图片缩略图**（`AgentChatThread.vue:2397-2398`），**根本不负责 agent 产生的附件！**<br>真正导致「agent 产生的文件经常看不了」是四重叠加限制：<br>① Hermes 卡片 `InlineAttachmentCard.vue:156-181,365-367` 只对 `isImage` 挂载 `imageButton` 并触发 `loadHermesPreview()`，音视频（`390-392`）永远拿不到 `effectiveUrl` 而跌落成纯文件卡片；PDF/HTML/文本在 Hermes 会话中 `opensWorkspaceFile` 恒为 `false`（`43`），既无内联渲染也无预览按钮。<br>② `src-tauri/tauri.conf.json:28-39` CSP 未配置 `media-src` 与 `frame-src`，默认落回 `default-src 'self'`，**会直接拦截 Tauri WebView 中的 `<video src="blob:">`/`<audio src="blob:">`/`<iframe src="blob:">`**。<br>③ `src/services/messageSegments.ts:60-102` `inferMimeFromPath` 缺失 `html/htm/txt/log/heic/avif/docx/xlsx/pptx` 等后缀，全落回 `application/octet-stream`。<br>④ 非 Hermes 会话走 WS `file.read` → `workspace_tools.py:331-334` 对路径执行 `lstrip("/")` 后强拼 `safe_cwd / clean_rel`，**绝对路径必然 404**，且 `FileViewerDrawer.vue:160-162,351-368` 仅支持图片与文本，超 8 MiB 二进制被截断（`workspace_tools.py:351,357`）。 | `src/stores/fleet.ts:289-297`<br>`src/components/chat/AgentChatThread.vue:2383,2397-2398`<br>`src/components/chat/InlineAttachmentCard.vue:41-43,134-181,365-478`<br>`src-tauri/tauri.conf.json:28-39`<br>`src/services/messageSegments.ts:60-102`<br>`agent-node/agent_node/workspace_tools.py:319-375`<br>`src/components/chat/FileViewerDrawer.vue:160-162,351-368` |

---

## 1. 现状链路图

### 1.1 全局分流全景（Mermaid）

```mermaid
flowchart TD
    UI["聊天消息渲染 (AgentChatThread.vue:2728-2900)"]
    ParseNote["解析末尾 [附带文件] 块\nparseAttachmentNote (messageSegments.ts:122-143)"]
    Collect["提取内联附件 MEDIA/@file/@image + 写工具\ncollectMessageInlineAttachments (messageSegments.ts:343-452)"]

    UI --> ParseNote
    UI --> Collect

    %% 路径 A：inbox/preview
    ParseNote -->|"note.mime.startsWith('image/') && note.path\n(AgentChatThread.vue:2398)"| InboxQ["queueInboxPreview / pumpInboxQueue\n(AgentChatThread.vue:2372-2391)"]
    InboxQ --> FetchInbox["fleet.fetchInboxPreview\n(src/stores/fleet.ts:289-297)"]
    FetchInbox --> CoreInbox["GET /api/v1/fleet/inbox/preview\n(backend/app/fleet/routes.py:128-172)"]
    CoreInbox --> CoreDisk["Core 本机直读 FileResponse\n(.studiolo-inbox + allowedRoots + 白名单 + ≤20MiB)"]
    CoreDisk --> InboxImg["Blob -> ObjectURL -> img / openImageLightbox\n(AgentChatThread.vue:2754-2760,4211-4248)"]

    %% 路径 C1：attachment-note 非图片芯片
    ParseNote -->|"非图片 或 inbox 拉取失败\n(AgentChatThread.vue:2761-2769,2891-2899)"| EmitOpenFile["emit('openFile', path)"]

    %% 卡片分流
    Collect --> Card["InlineAttachmentCard.vue:41-43"]
    Card -->|"attachment.artifact 存在\n(路径 D: E2EE Blob)"| E2EE["ensureArtifactImagePreview / downloadArtifactToBrowser\n(src/stores/fleet.ts:4911-4950)"]
    Card -->|"hermesMedia && !artifact && !url\n(路径 B: Hermes 媒体中转)"| HermesBranch["hermesReference\n(InlineAttachmentCard.vue:41-42)"]
    Card -->|"非 Hermes 且有 filePath\n(路径 C: 工作区文件)"| WsBranch["opensWorkspaceFile = true\n(InlineAttachmentCard.vue:43,104-106)"]

    %% 路径 B 详细
    HermesBranch -->|"仅 isImage 挂载 imageButton 自动触发\n(InlineAttachmentCard.vue:156-181,365-373)"| HermesPrev["readHermesAttachment(purpose='preview')\n(src/stores/fleet.ts:4952-4971)"]
    HermesBranch -->|"点击下载按钮\n(InlineAttachmentCard.vue:245-304)"| HermesDl["readHermesAttachment(purpose='download')\n(src/stores/fleet.ts:4952-4971)"]
    HermesPrev --> FetchHM["fetchHermesMedia\n(src/services/fleet.ts:122-153)"]
    HermesDl --> FetchHM
    FetchHM --> CoreResolve["POST /api/v1/fleet/media/resolve\n(backend/app/fleet/routes.py:381-422)"]
    CoreResolve --> RpcNode["WS RPC hermes.media.relay\n(hub.py:385-418 -> daemon.py:1300-1318)"]
    RpcNode --> RelayNode["relay_hermes_attachment\n(agent-node/agent_node/hermes_media.py:219-352)"]
    RelayNode --> OpenFile["open_session_file\n(hermes_media.py:163-199)"]
    OpenFile -->|"已配 AList 且 size > 32MiB\n(hermes_media.py:288-314)"| AList["AList 外链发布\nexternal=True"]
    OpenFile -->|"常规中继 ≤ 32MiB\n(hermes_media.py:321-347)"| PutBytes["GET Hermes /api/files/download 逐块比对\n-> PUT /api/v1/fleet/media/relay/{id}\n(routes.py:425-433, media.py:214-255)"]
    AList --> Issue["MediaRelay.issue + 校验 PREVIEW_TYPES\n(media.py:256-311)"]
    PutBytes --> Issue
    Issue --> Redeem["POST /api/v1/fleet/media/redeem\n(routes.py:436-449, media.py:313-357)"]
    Redeem -->|"JSON 外链 / StreamingResponse 字节"| RenderHM["预览: 仅 Blob 渲染 img\n下载: openExternal 或 saveBlobToDevice"]

    %% 路径 C 详细
    WsBranch --> EmitOpenFile
    EmitOpenFile --> ChatOpen["ChatPage.openFilePreview\n(src/pages/ChatPage.vue:997-1008)"]
    ChatOpen --> WsRead["fleet.requestFileContent -> WS file.read\n(fleet.ts:5259-5288 -> daemon.py:1553-1569)"]
    WsRead --> ReadWs["read_workspace_file\n(workspace_tools.py:319-375)\n文本≤256KB / 二进制base64≤8MiB"]
    ReadWs --> Drawer["FileViewerDrawer.vue:160-172,351-368"]
```

### 1.2 两条核心路径逐跳调用链（带 `文件:行号`）

#### 路径 A：Core 本地文件预览（`/api/v1/fleet/inbox/preview`）

1. **产生源头**：用户发送带加密附件的消息后，`agent-node/agent_node/daemon.py:1041-1075`（`_materialize_attachments`）将 E2EE 附件解密落盘至 `<session_cwd>/.studiolo-inbox/{prefix}-{safe_name}`；随后 `agent-node/agent_node/adapters/base.py:47-65`（`merge_prompt_with_attachments`）将 `[附带文件]\n- [已解密附件] {name} ({mime}): {local_path}` 追加到用户 prompt 尾部。
2. **前端解析与触发**：`src/components/chat/AgentChatThread.vue:2366-2368` 调用 `parseAttachmentNote`（`src/services/messageSegments.ts:122-143`）提取 `AttachmentNote[]`；`AgentChatThread.vue:2392-2403` 的 `watch` 遍历所有消息的 `attachmentNotesFor(msg)`，**仅当 `note.path && note.mime.startsWith('image/')`** 时调用 `queueInboxPreview(nodeId, note.path)`（`2372-2377`）。
3. **前端拉取**：`pumpInboxQueue()`（`AgentChatThread.vue:2378-2391`，并发上限 4）调用 `fleet.fetchInboxPreview(job.nodeId, job.path)`（`src/stores/fleet.ts:289-297`），发起 `GET ${route.origin}/api/v1/fleet/inbox/preview?node_id=...&path=...`（带 `Authorization: Bearer ${route.token}`），成功后 `URL.createObjectURL(await response.blob())`（`fleet.ts:296`）写入 `inboxUrls.value[job.path]`（`AgentChatThread.vue:2384`）。
4. **Core 鉴权与读盘**：`backend/app/fleet/routes.py:128-172`（`inbox_preview`）：
   - `132,140-142`：`current_user` 鉴权并查 `AgentNode(id == node_id, user_id == user.id)`；
   - `143-146`：`Path(path).expanduser().resolve(strict=True)` 解析宿主机真实路径；
   - `147-148`：校验 `target.is_file()` 且 `INBOX_DIR_NAME (".studiolo-inbox") in target.parts`；
   - `149-150`：校验 `st_size <= 20 * 1024 * 1024`（超限 400）；
   - `151-163`：若 `node.allowed_roots_json` 非空则校验 `target` 位于其中某 root 下（否则 404）；
   - `164-166`：校验 `target.suffix.lower() in INBOX_PREVIEW_SUFFIXES`（`121-124`，13 个后缀，否则 400）；
   - `167-172`：`mimetypes.guess_type` 猜 MIME，返回 `FileResponse` + `Cache-Control: private, max-age=86400`。
5. **前端展示**：`AgentChatThread.vue:2754-2760` 用 `<img :src="inboxUrls[note.path]">` 渲染缩略图；点击触发 `openImageLightbox(inboxUrls[note.path], note.name, async () => {})`（`2759`，注意下载回调为空函数），弹出 `<dialog ref="lightboxEl">`（`4211-4248`）。

#### 路径 B：Hermes 媒体中转（`media.py` + `hermes_media.py`）

1. **附件发现**：`src/services/messageSegments.ts:343-452`（`collectMessageInlineAttachments`）收集消息中的 `media[]`、`artifacts[]` 以及「`write/create/save/export` 工具写过且正文提及路径/文件名」的记录（`422-449`）；`splitTextByInlineMedia`（`257-338`）再把正文里的 `MEDIA:`/`@file:`/`@image:` 指令（`57-58,149-170`）转为 `InlineMediaAttachment` 并用 `inferMimeFromPath`（`60-102`）推断 MIME。
2. **卡片路由判定**：`AgentChatThread.vue:2738-2748,2879-2890` 将 `:hermes-media="effectiveProvider === 'hermes'"` 传入 `InlineAttachmentCard.vue`；组件在 `InlineAttachmentCard.vue:41-42` 计算 `hermesReference = props.hermesMedia && !props.attachment.artifact && !props.attachment.url ? props.attachment.filePath : undefined`。
3. **触发条件**：
   - **预览 (`purpose="preview"`)**：`InlineAttachmentCard.vue:365-373` 仅在 `isImage` 为真时渲染 `ref="imageButton"`；`watch`（`156-181`）观测到 `button` 存在且非 `streaming` 时，经 `IntersectionObserver` 调用 `loadHermesPreview()`（`134-154`），点击缩略图 `openImage()`（`183-196`）也会兜底调用。
   - **下载 (`purpose="download"`)**：点击下载按钮触发 `handleDownload()`（`InlineAttachmentCard.vue:230-361`），调用 `fleet.readHermesAttachment(sessionKey, reference, 'download', ...)`（`247-260`）。
4. **前端两步换票取流**：`src/stores/fleet.ts:4952-4971`（`readHermesAttachment`，先校验节点在线且声明 `hermes-media-v1`）→ `src/services/fleet.ts:122-153`（`fetchHermesMedia`）：
   - 第一步：`POST /api/v1/fleet/media/resolve`（`132-134`）换取 `{ ticket, expiresIn, sizeBytes }`；
   - 第二步：`POST /api/v1/fleet/media/redeem`（`137-140`，带头 `X-Studiolo-Media-Link: 1`），若返回 `application/json` 转 `external` 结果（`141-143`，`src/services/hermesMedia.ts:6-20`），否则 `readWithProgress`（`services/fleet.ts:81-120`）流式聚合为 `Blob` 并校验字节长度一致（`hermesMedia.ts:22-25`）；若票据 410 自动重试一次（`services/fleet.ts:149-151`）。
5. **Core 中转调度**：
   - `POST /api/v1/fleet/media/resolve`（`backend/app/fleet/routes.py:381-422`）：校验用户、节点归属与未吊销（`386-392`）、节点在线且含 `hermes-media-v1` 能力（`394-401`）→ `relay.reserve(scope, payload)` 占用并发槽（上限 `MAX_TRANSFERS=8`，`media.py:22,154-160`）→ `fleet_hub.call_node_rpc(..., "hermes.media.relay", maxBytes=relay.max_bytes)`（`routes.py:406-412`，`backend/app/fleet/hub.py:385-418`）。
   - `PUT /api/v1/fleet/media/relay/{transfer_id}`（`routes.py:425-433` → `media.py:214-255` `accept_bytes`）：校验 `sn_live_` 节点身份与 `scope`、检查 `Content-Length <= self.max_bytes`（32 MiB），流式写入 `TemporaryFile(mode="w+b")`（`232-246`）。
   - `relay.issue(transfer_id, result)`（`routes.py:418` → `media.py:256-311`）：校验 `sessionId`、`sizeBytes`、`_valid_filename`；**若 `purpose == "preview"` 且 `content_type not in PREVIEW_TYPES`（6 种图片），抛出 415 `media_preview_unsupported`**（`280-281,301-302`）；通过后将 transfer 键替换为一次性 `ticket`（有效期 60s，`config.py:32`）。
   - `POST /api/v1/fleet/media/redeem`（`routes.py:436-449` → `media.py:313-357`）：校验票据归属与过期；外链模式（带 `X-Studiolo-Media-Link: 1`）写脱敏审计并返回 JSON（`337-350`），常规模式返回 `MediaDownload(StreamingResponse)`（`113-137,357`），每 64KB 流出并在 `finally` 销毁临时文件。
6. **agent-node 验权与取字节**：
   - `agent-node/agent_node/daemon.py:1300-1318` 接收 `hermes.media.relay`，调用 `relay_hermes_attachment`（`agent-node/agent_node/hermes_media.py:219-352`）；
   - 向本机 Hermes Gateway 查询 `/api/sessions/{session_id}` 获取 `cwd`（`256-262`），校验附件归属（live history / `written_paths` / `restore_written_paths` / `/messages` 历史，`263-283`）；
   - `open_session_file`（`162-199,287`）：绝对路径（含 `~`）校验 `allowed_roots`，相对路径同时校验 `allowed_roots` 与 `is_relative_to(cwd)`；逐级 `os.O_NOFOLLOW | os.O_DIRECTORY` + `os.O_NOFOLLOW | os.O_NONBLOCK` 打开文件防止 symlink 调包；校验 `S_ISREG`、`st_size > 0`、`st_size <= max_bytes`；
   - 若配置了 AList 且 `size > config.alist.threshold_bytes`（默认 32 MiB，`alist_publish.py:24`），走 `LinkPublisher.publish` 缓存并返回 `external: True`（`288-314`）；否则校验 `size <= relay_limit`（`321-322`），从 Hermes `/api/files/download` 流式拉取并与 pinned `source` fd 逐 64KB 字节比对防 TOCTOU（`324-337`），`PUT` 到 Core `/api/v1/fleet/media/relay/{transfer_id}`（`339-344`），经 WS 回传 `HermesMediaResult`（`daemon.py:1317`，`routes.py:692-697`）。

### 1.3 前端条件分流汇总表

| 附件来源 / 会话条件 | 判定位置（`文件:行号`） | 当前走向 |
|---|---|---|
| `[附带文件]` 且 `mime.startsWith('image/')` 且 `path` 非空 | `AgentChatThread.vue:2397-2398,2755` | **路径 A**：Core `GET /api/v1/fleet/inbox/preview` |
| `[附带文件]` 非图片，或图片拉取失败 | `AgentChatThread.vue:2761-2769,2891-2899` | **路径 C**：`emit('openFile', path)` → WS `file.read`（绝对路径当前必 404） |
| `InlineAttachmentCard` 且 `attachment.artifact` 非空 | `InlineAttachmentCard.vue:55,241` | **路径 D**：E2EE Blob 解密（`/api/v1/fleet/artifacts/...` 或 LAN 直连） |
| `InlineAttachmentCard` 且 `provider === 'hermes'`、无 `artifact`、无 `url`、有 `filePath` | `InlineAttachmentCard.vue:41-42` | **路径 B**：Hermes 媒体中转（当前仅 `isImage` 触发 `preview`，其余只能点 `download`） |
| `InlineAttachmentCard` 且非 Hermes、无 `artifact`、有 `filePath` | `InlineAttachmentCard.vue:43,104-106,439-444` | **路径 C**：`emit('openFile', filePath)` → WS `file.read` → `FileViewerDrawer.vue` |

---

## 2. 改动清单（按模块与文件）

### 2.1 后端（Core）

#### 1) `backend/app/config.py:30,87-93`
将 Hermes 中转默认上限与硬上限从 `32 MiB` 提升至 `50 MiB`（与 `space_max_file_bytes = 50 * 1024 * 1024` 在 `:28,82` 对齐），并放宽默认超时以适配 50 MiB 上行耗时：
```python
# backend/app/config.py:30-32
hermes_media_max_bytes: int = 50 * 1024 * 1024
hermes_media_timeout_seconds: int = 60  # 原 35，适配 50MiB 经家庭宽带上传
hermes_media_ticket_seconds: int = 60

# backend/app/config.py:87-93
hermes_media_max_bytes = int(environ.get("STUDIOLO_HERMES_MEDIA_MAX_BYTES", str(50 * 1024 * 1024)))
hermes_media_timeout_seconds = int(environ.get("STUDIOLO_HERMES_MEDIA_TIMEOUT_SECONDS", "60"))
if not 0 < hermes_media_max_bytes <= 50 * 1024 * 1024:
    raise RuntimeError("Hermes media byte limit must be between 1 byte and 50 MiB")
```
同时新增可选应急回滚开关（默认 `False`，见第 7 节）：
```python
inbox_preview_strict_inbox: bool = False  # env: STUDIOLO_INBOX_PREVIEW_STRICT_INBOX
```

#### 2) 新建共享路径/类型策略模块 `backend/app/fleet/media_policy.py`（供 `routes.py` 与 `media.py` 共用）
避免 `routes.py:121-125,167` 与 `media.py:24,189,279,300` 各自维护一套零散后缀表与不一致的 `mimetypes.guess_type`：
```python
MAX_PREVIEW_BYTES = 50 * 1024 * 1024

# 显式后缀 -> 标准 MIME（优先于 OS 依赖的 mimetypes.guess_type）
EXPLICIT_MEDIA_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".avif": "image/avif", ".heic": "image/heic", ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".html": "text/html", ".htm": "text/html",
    ".txt": "text/plain", ".log": "text/plain", ".md": "text/markdown",
    ".csv": "text/csv", ".json": "application/json",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

# 允许内联预览（inline）的 MIME 集合（用于 media.py PREVIEW_TYPES 与 inbox_preview Content-Disposition）
INLINE_PREVIEW_MIMES: frozenset[str] = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "image/heic", "image/svg+xml",
    "application/pdf",
    "text/html", "text/plain", "text/markdown", "text/csv", "application/json",
    "video/mp4", "video/webm", "video/quicktime",
    "audio/mpeg", "audio/wav", "audio/ogg", "audio/mp4",
})

# 允许通过 /inbox/preview 读取的扩展名白名单（含 inline + 仅下载类型）
ALLOWED_PREVIEW_SUFFIXES: frozenset[str] = frozenset(EXPLICIT_MEDIA_TYPES.keys())

# 必须以 attachment 返回（永不 inline）的 MIME
FORCE_ATTACHMENT_MIMES: frozenset[str] = frozenset({
    "application/zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
})

# 需要强 CSP sandbox 响应头的活跃文档 MIME
SANDBOX_CSP_MIMES: frozenset[str] = frozenset({"text/html", "image/svg+xml"})

def resolve_media_type(filename: str) -> str: ...
def is_sensitive_path(path: Path) -> bool: ...  # 规则详见第 3.3 节
```

#### 3) `backend/app/fleet/routes.py:120-172`（`inbox_preview`）
保留 `/api/v1/fleet/inbox/preview` 路径兼容旧客户端，按以下顺序重构校验与响应头：
```python
@router.get("/inbox/preview")
def inbox_preview(
    node_id: str,
    path: str,
    download: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    # 1. 节点归属 + 未吊销校验（修复 140 行未检查 revoked_at）
    node = db.scalar(select(AgentNode).where(AgentNode.id == node_id, AgentNode.user_id == user.id))
    if node is None or node.revoked_at is not None:
        raise HTTPException(404, "Not found")
    # 2. 强制要求 allowedRoots 非空（修复 151-163 行空列表逃逸漏洞！）
    roots = [str(item) for item in (node.allowed_roots_json or []) if str(item).strip()]
    if not roots:
        raise HTTPException(404, "Not found")
    # 3. 路径规范化 + 普通文件校验（去掉强制 INBOX_DIR_NAME in target.parts，除非开启回滚开关）
    try:
        target = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(404, "Not found")
    if not target.is_file():
        raise HTTPException(404, "Not found")
    if runtime_config.inbox_preview_strict_inbox and INBOX_DIR_NAME not in target.parts:
        raise HTTPException(404, "Not found")
    # 4. allowedRoots 边界校验（提前到大小/后缀校验之前，消除存在性侧信道！）
    if not _within_roots(target, roots):
        raise HTTPException(404, "Not found")
    # 5. 敏感凭据路径/文件名黑名单（命中一律 404，不暴露存在性）
    if is_sensitive_path(target):
        raise HTTPException(404, "Not found")
    # 6. 后缀白名单 & 50 MiB 上限
    suffix = target.suffix.lower()
    if suffix not in ALLOWED_PREVIEW_SUFFIXES:
        raise HTTPException(400, "Unsupported file type")
    if target.stat().st_size > MAX_PREVIEW_BYTES:
        raise HTTPException(413, "File too large")  # 或保持 400 兼容，见注释
    # 7. 显式 MIME + 安全响应头
    media_type = resolve_media_type(target.name)
    disposition = "attachment" if (download or media_type in FORCE_ATTACHMENT_MIMES) else "inline"
    headers = {
        "Cache-Control": "private, no-cache, no-transform",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(target.name, safe='')}",
    }
    if media_type in SANDBOX_CSP_MIMES:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    return FileResponse(target, media_type=media_type, headers=headers)
```
> **关于大文件（50 MiB）流式返回注意事项**：
> 1. `FileResponse`（`routes.py:17,168`）底层由 Starlette 以 64 KiB 分块异步读取并原生支持 `Range` / `206 Partial Content` 与 `ETag`，**切勿在路由中 `read_bytes()`**。
> 2. 响应头必须加 `no-transform`（配合 `deploy/vps-edge/Caddyfile:2` 的全局 `encode zstd gzip`），防止反代压缩破坏 `Content-Length` 与 `Range`。
> 3. `routes.py:150` 原超限返回 `400 "File too large"`，建议统一改为 `413` 并在前端 `fetchInboxPreview` 同时识别 400/413/415，便于给用户精确提示「文件超过 50 MB 上限」。

#### 4) `backend/app/fleet/media.py:24,113-137,154-160,189-191,256-311`
- `24`：`PREVIEW_TYPES` 改为引用 `media_policy.INLINE_PREVIEW_MIMES`（扩展覆盖 pdf/svg/html/log/txt/md/json/csv/mp4/webm/mov/mp3/wav/ogg/heic 及原有 6 种图片；**刻意排除** `zip`/`docx`/`xlsx`/`pptx`，这些类型 `purpose="preview"` 继续 415，前端直接走 `purpose="download"`）。
- `154-160`（`reserve`）新增**前置类型预检**：对 `payload.purpose == "preview"`，先从 `Path(payload.reference).name` 推断 `resolve_media_type`，若明确落入 `FORCE_ATTACHMENT_MIMES` 或非 `PREVIEW_TYPES`，**在发 WS RPC 和节点上传字节前直接抛 415**，避免 `accept_bytes`（`214-255`）白传 50 MiB 后再在 `issue()` 拒绝。
- `189,279,300`：将 `mimetypes.guess_type(filename)[0]` 替换为 `resolve_media_type(filename)`。
- `113-137`（`MediaDownload`）：
  - 将同步生成器 `iter(lambda: transfer.file.read(CHUNK_BYTES), b"")`（`120`）改为异步分块读取 `async def _stream_file()`（内部 `await asyncio.to_thread(transfer.file.read, CHUNK_BYTES)`），避免 50 MiB 文件读盘阻塞 uvicorn asyncio 事件循环；
  - `Content-Security-Policy` 策略细化：对 `SANDBOX_CSP_MIMES`（HTML/SVG）保留 `"sandbox"`；对 `application/pdf` 与音视频，若前端通过 `fetch` → `Blob` 加载不受响应头 CSP 影响，仍可保留 `"sandbox"`；仅当未来改为直链预览 PDF 时才需放宽 PDF 的 `sandbox` 头。

### 2.2 节点侧（agent-node）

#### 1) `agent-node/agent_node/config.py:37-38,138-139` & `agent-node/config.example.json:18-19`
- `HermesMediaConfig.max_bytes` 默认值 `32 * 1024 * 1024` → `50 * 1024 * 1024`（`config.py:37,138`）；
- `HermesMediaConfig.timeout_seconds` 默认值 `30` → `55`（略小于 Core 60s，保证节点先报 `media_timeout` 而非 Core 报模糊的 `rpc_timeout`，`config.py:38,139`）；
- `agent-node/config.example.json:18-19` 同步更新为 `"maxBytes": 52428800, "timeoutSeconds": 55`；
- `agent-node/agent_node/alist_publish.py:24` `DEFAULT_THRESHOLD_BYTES` **建议保持 `32 * 1024 * 1024`（32 MiB）不变**：已配置 AList 时 > 32 MiB 仍优先走外链直出（减轻 Core 与家庭宽带上行压力）；未配置 AList 或 AList 故障回退时，可由 `max_bytes = 50 MiB` 兜底走中继。

#### 2) `agent-node/agent_node/hermes_media.py:162-199`（`open_session_file`）
- 在 `173` 行路径归属校验之后、打开文件前，增加与 Core 同构的 `is_sensitive_path(path)` 守卫：若命中敏感凭据文件/目录（`.env`、`*.key`、`*.pem`、`.ssh`、`.git` 等），即使曾被工具提及也一律 `raise MediaError("media_forbidden")`。
- `relay_hermes_attachment`（`219-352`）：保持既有会话归属校验（`263-283`）与逐块比对（`327-338`）不变；大文件走 `relay_limit = min(limit, settings.max_bytes)`（`285`），升级后自然提升到 50 MiB。

#### 3) `agent-node/agent_node/workspace_tools.py:319-375`（`read_workspace_file`，修复非 Hermes 绝对路径 404）
- 现状 `331,334`：
  ```python
  clean_rel = str(rel_path or "").strip().lstrip("/")
  target = ensure_allowed_path(safe_cwd / clean_rel, allowed_roots)
  ```
  当非 Hermes 会话（Codex/OpenCode/Antigravity）或 `[附带文件]` 芯片传入绝对路径（如 `/Users/.../report.pdf`）时，`lstrip("/")` 会把绝对路径拼成 `safe_cwd/Users/...` 导致 404。
- 改为：
  ```python
  raw_path = str(rel_path or "").strip()
  if not raw_path:
      raise ValueError("文件路径不能为空")
  expanded = Path(raw_path).expanduser()
  candidate = expanded if expanded.is_absolute() else safe_cwd / raw_path
  target = ensure_allowed_path(candidate, allowed_roots)
  if is_sensitive_path(target):
      raise PermissionError("敏感凭据文件禁止预览")
  ```
- 对 `.log` / `.md` / `.json` / `.csv` / `.html` / `.svg` 等纯文本（不含 `\x00`），保持 ≤ 256 KiB 文本预览与截断提示（`324,363-375`）。

### 2.3 前端与 Tauri（`src/` + `src-tauri/`）

#### 1) `src-tauri/tauri.conf.json:28-39`（必改）
当前 `csp` 与 `devCsp` 仅含 `default-src`、`connect-src`、`img-src`、`style-src`，缺失 `media-src` 与 `frame-src`。必须补充：
```json
"csp": {
  "default-src": "'self'",
  "connect-src": "'self' ipc: http://ipc.localhost https: wss: http://127.0.0.1:* ws://127.0.0.1:* http://localhost:* ws://localhost:* http://[::1]:* ws://[::1]:*",
  "img-src": "'self' blob: data: https: http:",
  "media-src": "'self' blob: data:",
  "frame-src": "'self' blob:",
  "style-src": "'self' 'unsafe-inline'"
}
```
（`devCsp` 同步补齐；不放开 `script-src 'unsafe-inline'`、`unsafe-eval` 或通配符 `*`。）

#### 2) 新增前端统一策略模块 `src/services/mediaPreviewPolicy.ts`
单一真相源，统一 MIME 推断、渲染方式与加载策略：
```ts
export type AttachmentRenderMode =
  | 'image'
  | 'svg'
  | 'pdf'
  | 'video'
  | 'audio'
  | 'html-sandbox'
  | 'text'
  | 'download-only'

export const PREVIEW_MAX_BYTES = 50 * 1024 * 1024
export const HTML_SANDBOX_MAX_BYTES = 2 * 1024 * 1024
export const TEXT_INLINE_MAX_BYTES = 512 * 1024

export function inferMimeFromPath(filePath: string): string
export function classifyAttachmentRenderMode(fileName: string, mime?: string): AttachmentRenderMode
export function shouldAutoLoadPreview(mode: AttachmentRenderMode): boolean
// 仅 'image' | 'svg' 返回 true；'pdf' | 'video' | 'audio' | 'html-sandbox' | 'text' 返回 false（点击「预览」按需拉取）
export function isPreviewableMode(mode: AttachmentRenderMode): boolean
// 除 'download-only' 之外均返回 true
```

#### 3) `src/services/messageSegments.ts:60-102`
将 `inferMimeFromPath` 委托/同步至 `mediaPreviewPolicy.ts`，补齐：`heic` (`image/heic`), `avif` (`image/avif`), `html`/`htm` (`text/html`), `txt`/`log` (`text/plain`), `m4a` (`audio/mp4`), `docx`/`xlsx`/`pptx`（对应 OOXML MIME）。

#### 4) `src/stores/fleet.ts:289-297`（`fetchInboxPreview`）
增强返回结构、错误透传与下载支持：
```ts
export interface InboxPreviewResult {
  url: string
  blob: Blob
  mime: string
  sizeBytes: number
}

async function fetchInboxPreview(
  nodeId: string,
  filePath: string,
  options?: { signal?: AbortSignal; download?: boolean },
): Promise<InboxPreviewResult> {
  const route = requireFleetRoute()
  const params = new URLSearchParams({ node_id: nodeId, path: filePath })
  if (options?.download) params.set('download', '1')
  const response = await fetch(`${route.origin}/api/v1/fleet/inbox/preview?${params}`, {
    headers: { Authorization: `Bearer ${route.token}` },
    signal: options?.signal,
  })
  if (!response.ok) {
    // 解析后端 detail 错误码/文案（413 超限 / 400 不支持类型 / 404 不存在或被策略拒绝）
    throw await parseFetchError(response)
  }
  const blob = await response.blob()
  return {
    url: URL.createObjectURL(blob),
    blob,
    mime: response.headers.get('Content-Type') || blob.type || 'application/octet-stream',
    sizeBytes: blob.size,
  }
}
```

#### 5) `src/components/chat/InlineAttachmentCard.vue:24-29,41-82,134-196,364-478`
- **新增通用预览事件**：在 `defineEmits`（`24-29`）保留 `previewImage` 同时扩展或统一为 `previewMedia: [payload: { mode: AttachmentRenderMode; src: string; text?: string; title: string; mime: string; download: () => Promise<void>; handoff?: () => void }]`。
- **统一渲染模式判定**（`71-81`）：用 `const renderMode = computed(() => classifyAttachmentRenderMode(props.attachment.fileName, props.attachment.mime))` 取代零散的 `isImage`/`isVideo`/`isAudio`。
- **打通多路径预览加载**（`134-181`）：
  - `image` / `svg`：保持 `IntersectionObserver` 自动懒加载（Hermes 走 `readHermesAttachment(..., 'preview')`；非 Hermes 若有 `filePath` 且无 `url`，可优先尝试 `fetchInboxPreview(nodeId, filePath)`，404 时降级不报错）；
  - `video` / `audio`：当 `effectiveUrl` 尚未就绪时，卡片展示「加载播放」/「预览」按钮，点击后按需调用 `loadPreview()` 拉取 `Blob`（带进度），拉取完成后原地切换为 `<video controls>` / `<audio controls>`（复用现有 `390-421` 模板），监听 `@error` 在编解码不支持（如 HEVC `.mov`）时提示「当前浏览器不支持此视频编码，请下载后用系统播放器打开」；
  - `pdf` / `html-sandbox` / `text`：卡片展示「预览」按钮（Hermes 与非 Hermes 均可见！修复现有 `439` 行 Hermes 下没有预览按钮的问题）；点击后按需拉取 `Blob`：
    - `pdf` → 以 `blob:` URL 打开预览弹窗（`<iframe :src="url">`）；
    - `html-sandbox` → `blob.size <= HTML_SANDBOX_MAX_BYTES` 时 `await blob.text()` 后以 `<iframe sandbox="" :srcdoc="...">` 打开，超 2 MiB 提示「HTML 文件较大，请下载后在浏览器查看」；
    - `text`（`.txt`/`.log`/`.md`/`.json`/`.csv`）→ 非 Hermes 优先走 `emit('openFile', filePath)` 在 `FileViewerDrawer` 打开（享受行号、引用、Blame）；Hermes 走 `readHermesAttachment(..., 'preview')` 取前 512 KiB 文本在预览弹窗展示，完整文件走下载；
  - `download-only`（`zip`/`docx`/`xlsx`/`pptx`）：**不显示「预览」按钮**，仅保留「下载」按钮（下载完成后切换为「已保存」，点击走 `openSavedDownload` 用系统默认应用打开，`InlineAttachmentCard.vue:109-124,464-467`）。
- **外部大文件预览降级**：`loadHermesPreview`（`144`）遇到 `media.kind === 'external'`（> 32 MiB 走 AList 外链）时，保持明确提示「文件超过内联预览阈值，请点击下载」并允许一键触发 `handleDownload()`。

#### 6) `src/components/chat/AgentChatThread.vue:2183-2295,2360-2403,2751-2770,2891-2899,4211-4248`
- **升级预览弹窗**（`4211-4248` `<dialog ref="lightboxEl">`）：支持按 `mode` 渲染：
  - `image` / `svg` → `<img :src="lightboxSrc" />`
  - `pdf` → `<iframe :src="lightboxSrc" class="lightbox-pdf" />`（Android WebView 检测 `isAndroidLocal()` 时额外提示「Android 内置视图不支持 PDF，请点右上角下载后用系统应用打开」）
  - `video` / `audio` → `<video controls>` / `<audio controls>`
  - `html-sandbox` → `<iframe sandbox="" :srcdoc="lightboxHtmlDoc" referrerpolicy="no-referrer" class="lightbox-html" />`
  - `text` → `<pre class="lightbox-code">`
- **修复两个既有遗留问题**：
  1. `AgentChatThread.vue:2759` 点击 `[附带文件]` 图片缩略图时，把空函数 `async () => {}` 改为真实的 `saveBlobToDevice(blob, note.name)` 下载回调；
  2. `AgentChatThread.vue:2361` 的 `inboxUrls` 当前从未调用 `URL.revokeObjectURL`——在 `onUnmounted` 以及切换会话时遍历 revoke，防止 50 MiB 文件引发 WebView 内存泄漏。
- **`[附带文件]` 非图片芯片**（`2761-2769,2891-2899`）：点击芯片时，根据 `classifyAttachmentRenderMode(note.name, note.mime)` 分流——`pdf`/`video`/`audio`/`html-sandbox`/`svg` 先尝试 `fetchInboxPreview` 弹窗预览，404（异机）时再回退 `emit('openFile', note.path)`；`download-only` 直接触发下载。

---

## 3. 安全分析：从 `.studiolo-inbox` 放宽到 `allowedRoots` 任意路径

### 3.1 边界变化对照

| 维度 | 现状（仅 `.studiolo-inbox`） | 方案 B（`allowedRoots` 内任意路径） | 结论 |
|---|---|---|---|
| 身份鉴权 | `current_user` JWT + 节点 `user_id` 归属（`routes.py:132,140`） | 同左 + 补齐 `node.revoked_at is None`（与 `routes.py:391,445` 对齐） | 持平（略增强） |
| 路径穿越/软链逃逸 | `Path.resolve(strict=True)` + `root_path in target.parents`（`routes.py:144,159`） | 同左 + **修复空 `allowedRoots` 跳过校验漏洞** + 调整校验顺序消除存在性侧信道 | **修补既有漏洞** |
| 可达文件集合 | 仅 `<root>/**/.studiolo-inbox/**`（由节点解密写入的附件） | 节点配置的所有 `allowedRoots` 子树（常包含整个 `~/Projects`、`~/.hermes/workspace`） | **暴露面显著扩大** |
| 会话级授权（Hermes） | `hermes_media.py:263-283` 强制校验助手引用/写工具写入 | **不变**，仅放宽 `PREVIEW_TYPES` 与上限至 50 MiB | 增量风险可控 |
| Core 本地接口授权（`/inbox/preview`） | 无会话上下文校验，纯路径 GET | 无会话上下文校验，且可遍历任意 `allowedRoots` 路径 | **核心真实风险点** |

### 3.2 哪些是真实风险，哪些只是形式差别？

#### 真实风险（必须做工程兜底）
1. **`allowed_roots_json` 为空时的全盘读取漏洞（致命）**：`backend/app/fleet/routes.py:151-163` 当前写成 `if roots:`。一旦去掉 `INBOX_DIR_NAME not in target.parts`（`147`），一个刚创建尚未连上上报 `allowedRoots` 的节点，其 `allowed_roots_json` 为 `[]`，调用 `/inbox/preview?node_id=...&path=/etc/hosts` 或 `/Users/.../.env` 会**完全绕过目录限制**。
2. **工作区与 Agent 目录内的凭据外泄**：典型 `allowedRoots`（如 `~/Projects`、`~/.hermes/workspace`、`agent-node/config.example.json:4-6`）天然存放：
   - `.env`、`.env.local`、`.env.core`（本仓库根目录就存在 `.env.core`）；
   - TLS/SSH 私钥与证书库：`*.key`、`*.pem`、`*.p12`、`*.pfx`、`*.kdbx`、`id_rsa*`、`id_ed25519*`；
   - 云/工具凭据 JSON 与配置：`credentials.json`、`service-account*.json`、`token.json`、`auth.json`、`.git/config`（可能含明文 PAT）、`.npmrc`、`.pypirc`、`.netrc`。
   - **关键点**：即使保留后缀白名单，`.json` / `.txt` / `.log` / `.csv` / `.zip` 均在放宽后的白名单内！一旦客户端发生 XSS、JWT 泄露、或用户在聊天中被 Prompt Injection 诱导点击恶意构造的预览链接，攻击者可直接通过 `GET /api/v1/fleet/inbox/preview` 无痕批量拉取上述 JSON/LOG/ZIP 凭据文件（无任何审批提示）。
3. **跨根目录存在性探测侧信道**：`routes.py:149-150` 在 `allowedRoots` 校验（`152-163`）之前先 `stat().st_size > MAX` 返回 400，导致请求 `allowedRoots` 之外的超大文件返回 400 而不存在返回 404，可被用于探测宿主机文件存在性。
4. **长缓存导致敏感工作区文件落盘残留**：`routes.py:171` 的 `Cache-Control: private, max-age=86400` 会让 WebView/浏览器磁盘缓存工作区文件 24 小时。

#### 形式差别（相对低风险或与既有能力等价）
1. **已登录合法用户本身即可读工作区**：当前已登录用户通过 WS `file.read`（`backend/app/fleet/hub.py:30`、`agent-node/agent_node/daemon.py:1553-1569`、`workspace_tools.py:319-375`）本就可以读取同一节点 `allowedRoots` 内任意文本及 ≤ 8 MiB 二进制文件，且可以通过 `prompt.send` 让 Agent 读取工作区文件。因此「从 `.studiolo-inbox` 放宽到 `allowedRoots`」在「合法用户主动操作」模型下并未突破主体的权限边界；真正的安全差异在于 **HTTP 接口脱离了会话上下文，且扩大了凭据泄露时的自动化收割半径**。
2. **Hermes 媒体中转的 `PREVIEW_TYPES` 扩展**：文件此前已可通过 `purpose="download"` 完整下载（`media.py:256-311` 仅对 `purpose="preview"` 检查 `PREVIEW_TYPES`），因此把 PDF/视频/音频/文本加入 `PREVIEW_TYPES` 并不增加服务端可读取的文件集合，真正的增量风险在于**客户端内联渲染 HTML/SVG 时的脚本执行**（详见第 4 节）。

### 3.3 建议的纵深兜底规则

建议在 Core（`backend/app/fleet/media_policy.py`）与节点（`agent-node/agent_node/hermes_media.py`、`workspace_tools.py`）落地**五层统一防线**：

1. **强制 `allowedRoots` 非空 + 严格校验顺序**：
   `节点归属 & 未吊销` → `allowedRoots 非空且命中` → `敏感路径黑名单` → `后缀白名单` → `文件大小上限`。越界、不存在、敏感命中**统一返回 404**，不泄露存在性。
2. **敏感路径/文件名硬拒绝清单（零误杀基线）**：
   - **禁止路径片段**（`target.parts` 任意一级命中即拒，不区分大小写）：
     `.git`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.studiolo-core`
   - **禁止文件名/后缀模式**（`target.name.lower()` 命中即拒）：
     - 环境变量文件：`.env` 以及 `.env.*`（豁免 `.env.example` / `.env.sample` / `.env.template`）
     - 私钥/密钥库后缀：`*.key`, `*.pem`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.kdbx`, `*.ppk`
     - 知名凭据文件：`id_rsa`, `id_rsa.*`, `id_ed25519`, `id_ed25519.*`, `id_ecdsa`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `credentials.json`, `application_default_credentials.json`, `auth.json`, `secrets.json`, `service-account*.json`, `*client_secret*.json`
   - *说明*：刻意不使用过于宽泛的 `*secret*` 或 `*token*` 模糊匹配，避免误杀正常的业务文档（如 `token-usage-report.csv`）；上述精确规则同时拦截真实高危凭据且几乎零误杀。
3. **坚持后缀白名单，不放开任意后缀**：仅允许第 5 节映射表中的明确后缀，拒绝 `.sh`/`.bat`/`.ps1`/`.exe`/`.dmg`/`.app`/`.db`/`.sqlite`/`.sqlite3`/`.plist`/`.conf`/`.ini` 等可执行或数据库/配置类型。
4. **禁止 URL Query 传 Token**：`/api/v1/fleet/inbox/preview` 维持仅接受 `Authorization: Bearer` 头（与 `routes.py:597,742` 一致），绝不为了 `<video src="...">` 直链而开放 `?token=`（防止 Token 落入 Caddy/反向代理日志、浏览器历史和 `Referer`）。
5. **响应头强制防嗅探与防强缓存**：所有响应带 `X-Content-Type-Options: nosniff` + `Cache-Control: private, no-cache, no-transform`；非内联类型带 `Content-Disposition: attachment`；HTML/SVG 带 `Content-Security-Policy: sandbox`。

---

## 4. HTML / SVG 在 Tauri WebView 中的内联风险与安全做法

### 4.1 风险分析（为什么 Tauri WebView 比普通网页更敏感）

Studiolo 桌面端运行在 Tauri v2 WebView 中（`src-tauri/tauri.conf.json:1-65`，origin 为 `tauri://localhost` / `http://tauri.localhost`，`backend/app/main.py:80`），且：
- 主窗口 `localStorage` 存有 Core 访问凭证 `studiolo:access-token`（`tests/fleet.test.mjs:242`）；
- 主窗口上下文注入了 Tauri IPC 桥（`@tauri-apps/api/core` `invoke`，如 `save_download_file_b64`、`open_saved_path`、`open_external_url`，`src-tauri/src/lib.rs:172-194,497-504`）；
- 现有 `MarkdownMessage.vue:271-277` 已对代码块 HTML/SVG 使用 `<iframe sandbox="allow-scripts" :srcdoc="...">`，但附件文件往往来自第三方仓库、爬虫抓取或模型生成，攻击面更大。

具体风险拆解：

| 渲染方式 | 脚本能否执行 | 真实风险 |
|---|---|---|
| `<iframe src="blob:...">` **无 `sandbox`**，或 `sandbox="allow-scripts allow-same-origin"` | **能** | **严重（提权级）**：`blob:` URL 继承主窗口 origin；脚本可读写 `window.parent.localStorage` 窃取 JWT，并访问主窗口 Tauri IPC 调用系统命令。 |
| `<iframe sandbox="allow-scripts" srcdoc="...">`（无 `allow-same-origin`） | **能**（在 opaque `null` 源内） | **中等**：无法碰 `localStorage` 和 Tauri IPC，但仍可：① 死循环卡死 WebView 渲染进程；② 发起外网请求泄露页面数据或探测本机 `127.0.0.1:*` 服务（如本地 Hermes Gateway / sidecar）；③ 在 iframe 内伪造登录弹窗。 |
| `<iframe sandbox="" srcdoc="...">`（空 sandbox，无 `allow-scripts`） | **不能** | **极低**：脚本、表单、弹窗、顶层跳转全部禁用；仅静态 HTML/CSS 排版生效。若不加 CSP 仍可能触发外链 `<img src="https://...">` 隐私泄露。 |
| `<img src="blob:...">` 渲染 `image/svg+xml` | **不能** | **极低**：W3C SVG-in-img 规范强制在 `<img>` 中禁用 `<script>`、事件属性（`onload`）与外部子资源请求。 |
| 顶层打开/直链访问 `/inbox/preview?path=...html` 或 `...svg`（服务端无 CSP） | **能**（在 Core 源内） | **高危（同源 XSS）**：当前 `backend/app/fleet/routes.py:168-172` **没有** `Content-Security-Policy: sandbox` 和 `X-Content-Type-Options: nosniff`，直接访问该 URL 会在 Core 域执行脚本。 |

### 4.2 推荐落地方案（兼顾可用性与安全）

1. **SVG（`.svg`）——用 `<img>` 内联渲染 + 服务端强沙箱头**：
   - **前端**：严格只通过 `<img :src="blobUrl">` 展示（与 PNG/JPEG 同路径，绝不使用 `v-html` / `<object>` / 无沙箱 `<iframe>`），彻底利用 WebView 规范禁用脚本与外链。
   - **后端**（`routes.py:168-172` & `media.py:122-128`）：返回 `Content-Type: image/svg+xml` + `X-Content-Type-Options: nosniff` + `Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'`，堵死用户复制直链或浏览器打开的 XSS 路径。

2. **HTML（`.html` / `.htm`）——严格零脚本 `sandbox=""` 静态预览，交互型页面降级「下载后用系统浏览器打开」**：
   - **后端**（`routes.py:168-172` & `media.py:122-128`）：返回 `Content-Type: text/html; charset=utf-8` + `X-Content-Type-Options: nosniff` + `Content-Security-Policy: sandbox`。
   - **前端**：
     - 仅在用户主动点击「预览」且文件大小 `<= 2 MiB` 时将 `Blob` 读成文本；
     - 注入收紧后的 `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; font-src data:;">`（放在文档 `<head>` 首位）；
     - 渲染为 **`<iframe sandbox="" :srcdoc="safeDoc" referrerpolicy="no-referrer" />`**——**既不加 `allow-same-origin`，也默认不加 `allow-scripts`**；
     - 弹窗顶栏提供明确提示「安全沙箱已禁用脚本；若需查看交互图表，请点击下载后在系统浏览器中打开」及一键下载按钮。
   - *取舍说明*：相比给本地 HTML 开 `allow-scripts`（可能探测 `127.0.0.1` 本地端口、执行恶意脚本或把 WebView 卡死），**默认 `sandbox=""` 覆盖 80% 的静态报告/文档场景且零脚本风险**，需要 JS 交互的页面交给系统浏览器打开是最安全也最符合用户预期的分级方案。

3. **PDF（`.pdf`）——`blob:` iframe 预览 + 避开 `CSP: sandbox` 插件冲突**：
   - 浏览器/WebView2 的内置 PDF 查看器在 `<iframe>` 被加上 `sandbox` 属性或响应头强制 `sandbox` 时常会出现**白屏无法加载**。
   - **安全做法**：前端通过带 JWT 的 `fetch()` 拉取 PDF 为 `Blob`，生成 `blob:` URL，挂到**无 `sandbox` 属性的 `<iframe :src="blobUrl">`**（需要 `src-tauri/tauri.conf.json` 增加 `frame-src 'self' blob:`）；PDF 由浏览器内置 PDFium/PDFKit 沙箱引擎解析，不会执行 HTML JS；Android WebView 因系统无内置 PDF 渲染器，检测 `isAndroidLocal()` 后直接展示「下载并用系统应用打开」。

---

## 5. 前端类型 → 渲染方式映射表

### 5.1 判定代码位置

| 职责 | 文件与位置 | 说明 |
|---|---|---|
| 后缀→MIME 与渲染模式统一策略 | **新增** `src/services/mediaPreviewPolicy.ts` | 全前端唯一判定表，避免多组件分叉 |
| 消息内联提取时 MIME 推断 | `src/services/messageSegments.ts:60-102` | `inferMimeFromPath` 委托/同步至 `mediaPreviewPolicy.ts` |
| 卡片渲染与预览/下载分流 | `src/components/chat/InlineAttachmentCard.vue:41-82,134-196,364-478` | 决定自动懒加载 / 点击预览 / 仅下载 |
| 大图与通用媒体预览弹窗 | `src/components/chat/AgentChatThread.vue:2183-2295,2360-2403,2751-2770,4211-4248` | 灯箱扩展为多类型预览对话框 + `[附带文件]` 分流 |
| 非 Hermes 工作区文件抽屉 | `src/components/chat/FileViewerDrawer.vue:160-172,351-368` | 文本/代码（含 `.log`/`.json`/`.csv`/`.md`）与图片预览 |

### 5.2 全后缀映射与可行性取舍表

| 后缀 | 标准 MIME | 渲染方式 | 加载时机 | `inbox_preview` | `media.py` `PREVIEW_TYPES` | 兼容性、取舍理由与降级策略 |
|---|---|---|---|---|---|---|
| `.png` / `.jpg` / `.jpeg` / `.gif` / `.webp` / `.bmp` / `.avif` | `image/png` 等 | `img`（缩略图 + 灯箱） | 自动懒加载（`IntersectionObserver`） | 允许 (`inline`) | 允许 | 全平台原生支持；失败时显示占位与下载按钮。 |
| `.heic` | `image/heic` | `img`（失败自动降级下载） | 自动懒加载 | 允许 (`inline`) | 允许 | macOS WKWebView 原生支持；Windows WebView2 / Android 常触发 `img @error`，`previewFailed=true` 后提示「当前平台不支持 HEIC 内联，请下载查看」。 |
| `.svg` | `image/svg+xml` | `img`（禁用脚本） | 自动懒加载 | 允许 (`inline` + `CSP: sandbox`) | 允许 | 走 `<img>` 避免脚本执行；绝不走 `v-html`/`<object>`。 |
| `.pdf` | `application/pdf` | `pdf iframe`（弹窗内 `<iframe :src="blobUrl">`） | **点击「预览」按需加载** | 允许 (`inline`) | 允许 | 桌面 macOS/Windows WebView 原生支持 PDF 内联；Android WebView 无内置 PDF 渲染器，自动提示并一键「下载并用系统应用打开」。 |
| `.html` / `.htm` | `text/html` | `iframe sandbox`（`<iframe sandbox="" :srcdoc="...">`，禁用脚本，≤ 2 MiB） | **点击「预览」按需加载** | 允许 (`inline` + `CSP: sandbox`) | 允许 | 零脚本安全预览静态报告；> 2 MiB 或需 JS 交互时提示下载后用系统浏览器打开。 |
| `.txt` / `.md` / `.log` / `.json` / `.csv` | `text/plain` / `text/markdown` / `text/csv` / `application/json` | 文本代码预览（非 Hermes 走 `FileViewerDrawer`，Hermes 走预览弹窗 `<pre>`，超 512 KiB 截断+提供完整下载） | **点击「预览」按需加载** | 允许 (`inline`) | 允许 | `.log` 显式映射为 `text/plain`（弥补 Python/JS `mimetypes` 缺失）；大日志避免一次性塞满 DOM。 |
| `.mp4` / `.m4v` / `.webm` | `video/mp4` / `video/webm` | `video`（原地 `<video controls>` 或弹窗） | **点击「预览」按需加载** | 允许 (`inline`) | 允许 | 必须配置 `tauri.conf.json` `media-src: 'self' blob: data:`；按需加载避免消息流自动拉取几十 MB 视频；编码不兼容时 `@error` 降级提示下载。 |
| `.mov` | `video/quicktime` | `video`（有条件内联 + `@error` 降级下载） | **点击「预览」按需加载** | 允许 (`inline`) | 允许 | macOS WKWebView 原生支持 H.264/HEVC `.mov`；Windows WebView2 对非 H.264 `.mov` 可能无法解码，捕获 `<video @error>` 自动回退下载提示。 |
| `.mp3` / `.wav` / `.ogg` / `.m4a` | `audio/mpeg` / `audio/wav` / `audio/ogg` / `audio/mp4` | `audio`（`<audio controls>`） | **点击「预览」按需加载** | 允许 (`inline`) | 允许 | 需 `media-src: 'self' blob: data:`；`.ogg` 在 macOS WKWebView 兼容性较弱，失败时提示下载。 |
| `.zip` | `application/zip` | **仅下载** | 点击「下载」 | 允许 (`attachment`) | **不纳入**（走 `purpose="download"`） | 压缩包无内联渲染意义且含 Zip Bomb/路径穿越风险；下载后由系统归档工具打开。 |
| `.docx` / `.xlsx` / `.pptx` | OOXML 标准 MIME | **仅下载** | 点击「下载」 | 允许 (`attachment`) | **不纳入**（走 `purpose="download"`） | **可行性取舍**：WebView 无原生 Office 引擎，引入 JS 渲染库（docx-preview/SheetJS/pptx 解析）包体大、排版保真度低且扩大 XSS 攻击面；且桌面与 Android 已有 `saveBlobToDevice` + `openSavedDownload`（`src/services/saveDownload.ts:4-95`）一键唤起本地 Office/WPS/QuickLook，体验远胜网页简陋渲染。 |

> **为什么不把 `video/pdf/html` 设为自动加载？**
> 一条消息若产出 3 个 40 MiB 的视频或 PDF，自动拉取会瞬间并发占用 120 MiB 带宽与 WebView 内存，并撞上 Core 的 `MAX_TRANSFERS = 8`（`backend/app/fleet/media.py:22`）触发 `503 media_busy`。因此只有图片/SVG 自动懒加载，其余大媒体/文档均由用户点击「预览」按需拉取。

---

## 6. 测试计划

### 6.1 后端单测（`backend/tests/`，pytest）

1. **新建 `backend/tests/test_fleet_inbox_preview.py`**（目前 `/api/v1/fleet/inbox/preview` 零单测覆盖，新建独立测试文件并纳入 fleet 回归集，参见 `docs/progress-antigravity-acp.md:70`）：
   - `test_inbox_preview_allows_file_outside_inbox_within_allowed_roots`：非 `.studiolo-inbox` 子目录文件可正常 200 返回字节。
   - `test_inbox_preview_rejects_when_node_has_empty_allowed_roots`：验证修复 `routes.py:151-163` 空 `allowed_roots_json` 逃逸，必返 404。
   - `test_inbox_preview_rejects_outside_allowed_roots_and_symlink_escape`：越界路径及指向 `allowedRoots` 外的符号链接必返 404。
   - `test_inbox_preview_no_existence_oracle_for_oversized_outside_root`：`allowedRoots` 外存在 55 MiB 文件时必返 404（非 400/413），验证校验顺序修复。
   - `test_inbox_preview_blocks_sensitive_credential_files`（parametrize：`.env`, `.env.local`, `server.key`, `cert.pem`, `credentials.json`, `.git/config`, `.ssh/id_rsa`）：即使在 `allowedRoots` 内且后缀合法也必返 404。
   - `test_inbox_preview_allows_env_example_not_secret`：`.env.example` 若后缀在白名单外仍按后缀拒，确认正常文件如 `token-usage.csv` 不被误杀。
   - `test_inbox_preview_enforces_50mib_limit_and_expanded_suffixes`：覆盖 50 MiB 边界（≤ 50 MiB 通过、50 MiB + 1 拒绝）与全部新增后缀（`pdf`/`svg`/`html`/`log`/`mp4`/`webm`/`mov`/`mp3`/`docx`/`xlsx`/`pptx`）。
   - `test_inbox_preview_sets_security_headers_by_type`：验证 HTML/SVG 带 `Content-Security-Policy: sandbox...` 与 `X-Content-Type-Options: nosniff`；`zip`/`docx`/`xlsx`/`pptx` 及 `?download=1` 带 `Content-Disposition: attachment`；所有响应带 `Cache-Control: private, no-cache, no-transform`。
   - `test_inbox_preview_supports_range_206_and_rejects_revoked_node`：验证 `Range: bytes=0-15` 返回 206 及 `Content-Range`；已吊销节点/跨用户请求返回 404。
   - `test_inbox_preview_strict_inbox_flag_restores_legacy_restriction`：验证回滚开关 `STUDIOLO_INBOX_PREVIEW_STRICT_INBOX=true` 生效。

2. **更新并扩展 `backend/tests/test_fleet_hermes_media.py`**（现有 `1-331`）：
   - 更新 `:52` 断言 `assert command["maxBytes"] == 50 * 1024 * 1024`；
   - 新增 `test_hermes_media_preview_allows_expanded_inline_types`（parametrize：`report.pdf`, `diagram.svg`, `page.html`, `run.log`, `data.json`, `table.csv`, `clip.mp4`, `clip.webm`, `clip.mov`, `voice.mp3`）；
   - 新增 `test_hermes_media_preview_rejects_download_only_types_415`（parametrize：`archive.zip`, `doc.docx`, `sheet.xlsx`, `slides.pptx`），并断言在早拦截优化下**未触发节点上传字节**；
   - 新增 `test_hermes_media_accepts_50mib_limit_and_rejects_over_limit`。

3. **扩展 `backend/tests/test_runtime_config.py`**（现有 `1-55` 末尾追加）：
   - `test_hermes_media_max_bytes_default_50mib_and_rejects_above_50mib`。

### 6.2 agent-node 测试（`agent-node/tests/`，pytest）

1. **扩展 `agent-node/tests/test_hermes_media.py`**（现有 `1-509` 末尾追加）：
   - `test_open_session_file_rejects_sensitive_credential_paths`（parametrize：`.env`, `sub/.env.prod`, `priv.key`, `ca.pem`, `.git/config`, `.ssh/id_ed25519`, `credentials.json`）→ 抛 `MediaError("media_forbidden")`；
   - `test_hermes_media_default_config_max_bytes_is_50mib`；
   - `test_hermes_media_35mib_uses_relay_without_alist_and_external_with_alist`（验证 32~50 MiB 区间在无 AList 时成功中继、有 AList 时仍走外链）。
2. **更新 `agent-node/tests/test_hermes_ws.py:487-490`**：
   - 将 `file.truncate(32 * 1024 * 1024 + 1)` 同步更新为 `file.truncate(50 * 1024 * 1024 + 1)`（否则默认值升到 50 MiB 后该用例必挂）。
3. **扩展 `agent-node/tests/test_agent_node.py`**（参考现有 `:567` `file.read` 测试）：
   - `test_file_read_supports_absolute_path_inside_allowed_roots`（验证修复 `workspace_tools.py:331-334` `lstrip("/")` 问题）；
   - `test_file_read_rejects_sensitive_credential_file`。

### 6.3 前端 / Fleet 单测（`tests/`，`node --experimental-strip-types --test`）

1. **新建 `tests/media-preview-policy.test.mjs`**（并在 `package.json` 注册 `test:media-preview`）：
   - `inferMimeFromPath` 覆盖所有 20+ 后缀（含大小写混合与 Windows 反斜杠路径）；
   - `classifyAttachmentRenderMode` 逐一断言每个后缀落入正确模式（`image`/`svg`/`pdf`/`video`/`audio`/`html-sandbox`/`text`/`download-only`）；
   - `shouldAutoLoadPreview` 断言仅 `image`/`svg` 自动加载，`video`/`audio`/`pdf`/`html-sandbox`/`text` 按需点击加载；
   - **Tauri CSP 静态守卫测试**（效仿 `tests/cors-headers.test.mjs:1-48`）：读取 `src-tauri/tauri.conf.json`，断言 `csp` 与 `devCsp` 均包含 `media-src`（含 `blob:`）和 `frame-src`（含 `blob:`），且不含 `unsafe-eval` 或 `*`。
2. **扩展 `tests/fleet.test.mjs`**（在 `:2437` 既有内联媒体分段测试之后追加）：
   - `collectMessageInlineAttachments` + `splitTextByInlineMedia` 对 agent 写入并引用的 `.pdf` / `.html` / `.log` / `.mp4` / `.docx` 正确产出 MIME 而非 `application/octet-stream`；
   - `fetchInboxPreview` 校验请求 URL、Bearer 鉴权、`download=1` 参数及 413/415/404 错误透传。
3. **扩展 `tests/attachment-note.test.mjs`**（现有 `1-67` 末尾追加）：
   - 验证非 `.studiolo-inbox` 路径与 `.log`/`.html`/`.docx` 附件行解析正确。
4. **必跑既有门禁**：
   - `npm run test:fleet`、`npm run test:attachment`、`npm run test:cors`、`node --experimental-strip-types --test tests/hermes-media.test.mjs`、`npx vue-tsc --noEmit`（见 `package.json:14,21,35,38`）。

### 6.4 手工验证步骤

1. **准备测试夹具**：在节点 `allowedRoots` 内的普通项目目录（**非** `.studiolo-inbox`）创建：
   - 正常文件：`sample.png`、`vector.svg`（内嵌 `<script>window.__xss=1</script>`）、`report.pdf`、`page.html`（内嵌 `<script>alert(1); console.log(parent.localStorage)</script>`）、`app.log`、`data.json`、`table.csv`、`demo.mp4`（5 MB & 42 MB）、`clip.webm`、`sample.mov`、`voice.mp3`、`pack.zip`、`doc.docx`、`sheet.xlsx`、`deck.pptx`；
   - 边界文件：`over50m.mp4`（52 MB）、`.env`、`private.key`、`credentials.json`。
2. **Hermes 会话验收（桌面 Tauri macOS + 浏览器 Web）**：
   - 让 Hermes 写出并引用上述文件：验证 `png`/`svg` 自动展示缩略图（且 DevTools 确认 `window.__xss` 未执行）；
   - 点击 `pdf` / `mp4` / `webm` / `mp3` / `log` / `html` 的「预览」按钮：验证全部成功内联渲染，DevTools Console 无 CSP/CORS 报错，HTML 弹窗内脚本完全未执行；
   - 验证 `zip` / `docx` / `xlsx` / `pptx` 只显示「下载」按钮，点击下载后变成「已保存」，再点可直接调系统应用打开；
   - 验证 42 MB 文件可预览/下载，52 MB 文件（无 AList 时）给出明确超限提示（有 AList 时下载走外链）。
3. **非 Hermes 会话（Codex / OpenCode）与 `[附带文件]` 验收**：
   - 点击绝对路径生成的 PDF/日志/图片，验证 `workspace_tools.py` 不再 404，同机走 `/inbox/preview` 预览，异机优雅降级；
   - 连续覆写同名 `report.html` 两次，重新点击预览验证展示最新内容（未被 24h 旧缓存遮蔽）。
4. **安全与内存回归**：
   - 用 `curl -H "Authorization: Bearer $JWT"` 请求 `/api/v1/fleet/inbox/preview` 访问 `.env`、`private.key`、`credentials.json`、`/etc/passwd` 及 `allowedRoots` 外超大文件，确认全部返回 404；
   - 打开 5 个大文件预览并切换会话，在 WebView Memory Profiler 确认旧 `blob:` URL 已 revoke、内存回落。

---

## 7. 风险与回滚

### 7.1 核心风险矩阵

| 风险点 | 触发机理（带代码依据） | 缓解措施 |
|---|---|---|
| **1. 同名文件强缓存过期问题** | `backend/app/fleet/routes.py:171` 现有 `Cache-Control: private, max-age=86400`；`.studiolo-inbox` 文件名带 8 位 artifactId 前缀（`daemon.py:1064-1065`）基本不可变，但放宽到 `allowedRoots` 后 agent 会原地覆写 `report.html`/`chart.png`，用户会持续看到旧版。 | 改为 `Cache-Control: private, no-cache, no-transform`（Starlette `FileResponse` 自动带 `ETag`/`Last-Modified`，未改时 304 零流量），前端重开预览不永久锁死旧 URL。 |
| **2. Content-Type 猜测偏差** | `routes.py:167` 与 `media.py:189,279,300` 直接依赖 `mimetypes.guess_type`，在 Linux 精简镜像/Windows 注册表上 `.webp`/`.avif`/`.heic`/`.log`/`.md`/`.webm`/`.docx` 经常返回 `None` 或错误类型，导致误判 415 或无法播放。 | 引入显式 `EXPLICIT_MEDIA_TYPES` 映射表优先查表，完全不依赖宿主 OS 的 mime 数据库。 |
| **3. 50 MiB 大文件内存与磁盘压力** | ① Core：`MediaRelay`（`media.py:22,232`）8 并发 × 50 MiB 最多占 400 MiB `/tmp` 临时盘，且 `MediaDownload`（`media.py:120`）同步 `read(64KB)` 可能卡顿事件循环；<br>② 前端：`fetchInboxPreview`（`fleet.ts:296`）和 `readWithProgress`（`services/fleet.ts:98,119`）将 50 MiB 整份读入内存构建 `Blob`，加上 `AgentChatThread.vue:2361` 的 `inboxUrls` 当前不 revoke，极易 OOM；<br>③ Tauri 落盘：`saveBlobToDevice`（`src/services/saveDownload.ts:21-34`）把 50 MiB `Blob` 转 `binary` 字符串再 `btoa` 走 JSON IPC（`src-tauri/src/lib.rs:172-175`），峰值内存 ~250-300 MiB 且主线程可能卡顿 1~2 秒。 | ① `MediaDownload` 改为 `asyncio.to_thread` 异步分块读；<br>② 仅图片/SVG 自动加载，视频/PDF/HTML 强制点击按需加载，并在弹窗关闭/组件卸载时严格 `URL.revokeObjectURL`；<br>③ 后续（Phase 2）将 `save_download_file_b64` 升级为流式/分块写入 IPC。 |
| **4. HTTP Range 与反代压缩冲突** | ① `<video src="...">` 无法附带 `Authorization: Bearer` 头，因此预览统一由 `fetch()` 拉成 `Blob` 后再给 `<video src="blob:...">`（本地 Blob 原生支持任意拖动进度条，但首次播放需下载完整文件）；<br>② `deploy/vps-edge/Caddyfile:2` 开启了全局 `encode zstd gzip`，若响应缺少 `no-transform`，Caddy 对文本/JSON/HTML/SVG 实时压缩会剥离 `Content-Length`，导致 `readWithProgress`（`services/fleet.ts:85-88`）失去总进度且破坏 `Range`。 | 响应头统一加 `no-transform`；Caddy 对 `/api/v1/fleet/inbox/preview` 和 `/api/v1/fleet/media/redeem` 显式关闭压缩或依赖 `no-transform` 透传原字节。 |
| **5. 跨域（CORS）与 Tauri CSP 差异** | `backend/app/main.py:80-89` 在 `core` 模式放行 `tauri://localhost` / `http://tauri.localhost` / `https://tauri.localhost` 与 `Range`/`X-Studiolo-Media-Link`；但 `src-tauri/tauri.conf.json:28-39` 的 CSP 仅在 Tauri 打包/桌面端生效，**浏览器开发模式下测不出来**，漏配 `media-src`/`frame-src` 会导致桌面端视频/PDF 全黑屏。 | 在 `tests/media-preview-policy.test.mjs` 增加 `tauri.conf.json` CSP 自动化校验，并确保任何新增 `X-*` 头通过 `tests/cors-headers.test.mjs` 检查。 |
| **6. 50 MiB 上传触发超时** | 当前 `config.py:31` Core 超时 35s、`agent-node/config.py:38` 节点超时 30s；家庭宽带上行 20 Mbps 传 50 MiB 需 20s+，稍有抖动即 504 `media_timeout`。 | 默认超时同步调为节点 55s / Core 60s；已配 AList 的节点保持 `threshold_bytes = 32 MiB`，> 32 MiB 仍直出外链。 |
| **7. 跨平台媒体兼容差异** | `.heic` 仅 macOS WKWebView 原生支持；`.mov`（HEVC）在 Windows WebView2 可能黑屏；Android WebView 无内置 PDF 查看器。 | 前端所有 `<img @error>` / `<video @error>` / `<audio @error>` 与 Android PDF 分支都绑定友好降级 UI + 一键「下载并用系统应用打开」。 |

### 7.2 回滚方案

本改动**不涉及数据库迁移**（`0020_fleet_nodes_and_blobs.py` 无需变动）且**不破坏任何现有 API 契约**，支持两级无痛回滚：

1. **配置级秒级回滚（免发版）**：
   - 上限回退：Core 环境变量设 `STUDIOLO_HERMES_MEDIA_MAX_BYTES=33554432`（`backend/app/config.py:87`），agent-node 设 `STUDIOLO_HERMES_MEDIA_MAX_BYTES=33554432`（`agent-node/agent_node/config.py:138`），重启即恢复 32 MiB；
   - 路径边界回退：Core 设 `STUDIOLO_INBOX_PREVIEW_STRICT_INBOX=true`，重启即切回仅放行 `.studiolo-inbox` 目录。
2. **代码级分提交回滚**：
   - 实施时按 3 个解耦 commit 提交：
     - Commit 1：后端（`media_policy.py`、`routes.py`、`media.py`、`config.py`）+ 后端单测；
     - Commit 2：节点侧（`config.py`、`hermes_media.py`、`workspace_tools.py`、`config.example.json`）+ node 单测；
     - Commit 3：前端 + Tauri（`tauri.conf.json`、`mediaPreviewPolicy.ts`、`messageSegments.ts`、`fleet.ts`、`InlineAttachmentCard.vue`、`AgentChatThread.vue`）+ 前端单测。
   - 任一端出现问题均可独立 `git revert`：旧前端面对放宽后的后端依然完全兼容（未知类型走原有下载卡片）；旧节点连新 Core 仍按 `min(core_limit, node_limit)` 协商不报错。

---

## 8. 工作量估算

按「方案 B 完整落地（含安全兜底、Tauri CSP、通用预览弹窗与全套单测）」估算实际开发与验证人时：

| 分档 | 核心内容 | 估算工时 |
|---|---|---|
| **后端（Core）** | 新建 `media_policy.py`（显式 MIME + 敏感黑名单）；重构 `routes.py` `inbox_preview`（空 roots 守卫、校验顺序、安全头、50 MiB、应急开关）；扩展 `media.py` `PREVIEW_TYPES` + 早拦截 415 + 异步分块读；调整 `config.py` 上限与超时 | **3.5 ~ 4.5 h** |
| **节点（agent-node）** | 调整 `config.py` / `config.example.json` 50 MiB 与 55s 超时；`hermes_media.py` 增加敏感文件黑名单；修复 `workspace_tools.py:331` 绝对路径 `lstrip("/")` 404 并加黑名单 | **1.5 ~ 2.0 h** |
| **前端 + Tauri** | 更新 `src-tauri/tauri.conf.json` CSP；新建 `mediaPreviewPolicy.ts` 并同步 `messageSegments.ts`；增强 `fleet.ts` `fetchInboxPreview`；重构 `InlineAttachmentCard.vue` 多类型按需预览与降级；升级 `AgentChatThread.vue` 通用预览弹窗 + 修复 `inboxUrls` 内存释放与空下载回调 | **5.0 ~ 7.0 h** |
| **测试与手工联调** | 补齐 `test_fleet_inbox_preview.py`、`test_fleet_hermes_media.py`、`test_runtime_config.py`、`test_hermes_media.py`、`test_hermes_ws.py`、`test_agent_node.py`、`media-preview-policy.test.mjs`、`fleet.test.mjs`、`attachment-note.test.mjs`；执行桌面 Tauri（macOS/Windows）+ Web + 安全用例手工验收 | **3.5 ~ 4.5 h** |
| **合计（Phase 1 核心上线）** | 端到端完整实现 + 自动化测试 + 跨端验收 | **13.5 ~ 18.0 h**（约 2 ~ 2.5 个工作日） |
| *可选 Phase 2 增强* | Tauri 50 MiB 流式/分块落盘 IPC（替代 `saveDownload.ts:21-34` 一次性 `btoa`）；Caddyfile 针对预览路径显式关闭压缩 | **3.0 ~ 4.0 h** |
