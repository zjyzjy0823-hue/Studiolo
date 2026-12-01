# 任务：为「放宽附件预览限制（方案 B）」出实现计划（只分析，不写代码）

## 背景
Studiolo（`~/Projects/Nexa-LumaDock`）桌面聊天里，agent 产生的文件经常看不了，用户抱怨"条件太严苛"。
现状（我已核对过，你可以复验）：
- `backend/app/fleet/routes.py:120-160` `inbox_preview`：文件必须在 **`.studiolo-inbox`** 目录里、扩展名白名单 `INBOX_PREVIEW_SUFFIXES`（jpg/jpeg/png/gif/webp/bmp/heic/pdf/txt/md/csv/json/zip）、≤ 20MB、且在节点 `allowedRoots` 内。
- `backend/app/fleet/media.py:22-30` `PREVIEW_TYPES` 只有 6 种图片 MIME；其它类型 `purpose="preview"` 直接 415「此附件仅支持下载」。
- `agent-node/agent_node/hermes_media.py:163-200` `open_session_file`：绝对路径必须落在 `allowedRoots`，相对路径必须落在会话 cwd 内；超 `max_bytes` 报 `media_too_large`。
- 前端 `src/stores/fleet.ts:292` 走 `/api/v1/fleet/inbox/preview`。

## 方案 B 的目标（用户已认可方向）
1. 预览允许 `allowedRoots` 内**任意路径**的文件，不再强制 `.studiolo-inbox`（inbox 仍作为默认产物目录）。
2. 扩展类型覆盖：pdf / svg / html / log / json / csv / zip / mp4 / webm / mov / mp3 / docx / xlsx / pptx（按可行性取舍，说明理由）。
3. 大小上限 20MB → 50MB（并指出大文件流式返回要注意什么）。
4. 前端：哪些类型内联渲染（img / pdf / video / audio / iframe-html），哪些只给下载按钮；给出判定位置。

## 你要交的东西（这是唯一交付物，**不要改任何代码**）
写一份计划文档到 `docs/plan-media-preview-relax.md`，必须包含：

1. **现状链路图**：一次「点开附件」从前端到文件字节的完整调用链，标 `文件:行号`。要区分两条路径：
   - Core 的 `/fleet/inbox/preview`（本地文件预览）
   - Hermes 媒体中转（`media.py` + `hermes_media.py`，ticket/transfer 那套）
   说明前端在什么条件下走哪条。
2. **改动清单**：每个文件要改什么、改成什么形状（伪代码或签名即可），标 `文件:行号`。
3. **安全分析**：把"允许 allowedRoots 内任意文件"与"只允许 `.studiolo-inbox`"相比，具体多暴露了什么？哪些是真实风险（例如 `~/.hermes/workspace` 里可能有凭据文件）、哪些只是形式差别？给出你建议的兜底（比如拒绝 `.env`/`*.key`/`*.pem` 的规则、或只允许特定后缀）。
4. **HTML/SVG 的内联风险**：在 Tauri WebView 里用 `iframe`/`<img>` 渲染本地 HTML/SVG 会不会带脚本执行风险？给出安全做法（sandbox 属性、CSP、`Content-Disposition`、或直接降级为下载）。
5. **前端类型→渲染方式映射表**：每个后缀 → `img` / `pdf iframe` / `video` / `audio` / `iframe sandbox` / 仅下载。
6. **测试计划**：后端单测（哪些用例名）、agent-node 测试、fleet 测试、手工验证步骤。要指出仓库现有测试文件里该加在哪。
7. **风险与回滚**：这个改动最可能在哪出问题（缓存、Content-Type 猜测、大文件内存、Range 请求、跨域）、怎么回滚。
8. **工作量估算**：分档（后端 / 节点 / 前端 / 测试），给出你认为的实际小时数。

## 约束
- 只读代码，**不要修改任何文件**（除了写这一份计划文档）
- 不要 commit
- 计划里的每个断言都要带 `文件:行号`，不许凭印象
- 如果发现我上面的现状描述有错，直接指出并给证据
