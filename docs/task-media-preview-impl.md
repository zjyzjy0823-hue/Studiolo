# 任务：实现「附件预览放宽（含 HTML/SVG 沙箱预览）」

## 你的角色
你是实现者。计划已经写好，你按计划落地代码 + 测试，**不要 commit**。范围之外的东西一律不碰。

## 必读
1. `docs/plan-media-preview-relax.md` —— 完整实现计划（634 行），第 2 节是改动清单，第 3 节安全分析，第 4 节 HTML/SVG 风险，第 5 节映射表，第 6 节测试计划，第 7 节风险与回滚。
2. `docs/brief-media-preview-plan.md` —— 需求背景（可略读）。

## 范围（必须全部实现）
1. **后端 Core**
   - 新建 `backend/app/fleet/media_policy.py`：显式后缀→MIME、`INLINE_PREVIEW_MIMES`、`FORCE_ATTACHMENT_MIMES`、`SANDBOX_CSP_MIMES`、`is_sensitive_path()`。
   - 重构 `backend/app/fleet/routes.py` 的 `inbox_preview`：
     - **强制 `allowedRoots` 非空**（当前 `if roots:` 空列表会跳过全部路径校验，这是安全漏洞，必须修）
     - 校验顺序：节点归属/吊销 → 路径 resolve → roots 边界 → 敏感路径 → 后缀 → 大小（消除存在性侧信道）
     - 去掉强制 `.studiolo-inbox` 目录要求（保留一个默认 False 的 `inbox_preview_strict_inbox` 配置项用于回滚）
     - 上限 **50 MiB**，超限返回 413；后缀不允许返回 400/415
     - 响应头：`X-Content-Type-Options: nosniff`、`Content-Disposition`（inline/attachment 按 MIME 分类）、HTML/SVG 加 `Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'`
     - 用 `FileResponse`（保留 Range 支持），不要 `read_bytes()`
   - `backend/app/fleet/media.py`：`PREVIEW_TYPES` 改为引用 `media_policy.INLINE_PREVIEW_MIMES`；`reserve()` 阶段就按后缀做前置 415（现在会先收完整份字节再拒绝）；下载流改异步分块读。
   - `backend/app/config.py`：`hermes_media_max_bytes` 32 → 50 MiB，超时 35 → 60s，加上限校验。
2. **agent-node**
   - `agent-node/agent_node/config.py` + `config.example.json`：上限/超时对齐（50 MiB / 55s）。
   - `agent-node/agent_node/hermes_media.py`：敏感文件名/路径黑名单（`.env`、`*.pem`、`*.key`、`id_rsa*`、`.ssh/`、`.gnupg/`、`*.keychain*`、`secrets/` 等）。
   - `agent-node/agent_node/workspace_tools.py:331` 左右：`lstrip("/")` 导致绝对路径必然 404，改为正确的相对化逻辑，并复用同一份敏感路径黑名单。
3. **前端 + Tauri**
   - `src-tauri/tauri.conf.json`：`csp` 与 `devCsp` 补 `media-src`（`'self' blob: data:`）与 `frame-src`（`'self' blob:`）；**不许**放开 `script-src 'unsafe-inline'`/`unsafe-eval`/`*`。
   - 新建 `src/services/mediaPreviewPolicy.ts`：`inferMimeFromPath` 单一真相源（含 pdf/svg/html/htm/txt/log/heic/avif/m4a/docx/xlsx/pptx）、`classifyAttachmentRenderMode()`、各类大小阈值常量。
   - `src/services/messageSegments.ts`：`inferMimeFromPath` 改为复用上面的实现，不要留两份。
   - `src/stores/fleet.ts`：`fetchInboxPreview` 返回 `{url, blob, mime, sizeBytes}`，透传后端错误。
   - `src/components/chat/InlineAttachmentCard.vue`：按 `classifyAttachmentRenderMode` 分流 image/svg/pdf/video/audio/html-sandbox/text/download-only；Hermes 与非 Hermes 都要有可用的预览入口；video/audio 按需加载；下载仍走原路径。
   - `src/components/chat/AgentChatThread.vue`：预览弹窗按模式渲染（img / pdf iframe / video / audio / html-sandbox iframe / pre 文本）；HTML 走 `iframe sandbox=""` + `srcdoc`，超过 2 MiB 提示下载；顺手修 `inboxUrls` 从不 `revokeObjectURL` 的泄漏和一个空的下载回调。
   - **HTML/SVG 必须沙箱**：`iframe sandbox=""`（不允许脚本）、不设置 `allow-scripts`；后端同时下发 `CSP: sandbox`。二者缺一不可。

## 明确不做
- 不引入任何新依赖（前后端都不加 package/依赖）
- 不改 Hermes 上游代码、不改压缩/事件总线相关逻辑
- 不做 Phase 2（Tauri 流式落盘、Caddyfile 调整）
- 不动 `docs/` 里已有的其它文档

## 门禁（你必须自己跑，把真实输出贴进交付）
```bash
cd ~/Projects/Nexa-LumaDock
backend/.venv/bin/python -m pytest backend/tests -q            # 后端
cd agent-node && .venv/bin/python -m pytest -q && cd ..         # 节点（允许 1 条既有失败：缺 alembic 的 e2e）
npm run test:fleet                                              # 前端 store
npx vue-tsc --noEmit                                            # 类型
npm run build                                                   # 构建
```
新增测试至少覆盖：
- `inbox_preview`：允许 roots 内非 inbox 文件、拒绝 roots 外、**节点 allowedRoots 为空时必须 404**、50 MiB 边界、HTML/SVG 响应带 CSP sandbox
- `media_policy.is_sensitive_path`：`.env`/`*.pem`/`secrets/` 命中
- 前端 `mediaPreviewPolicy`：后缀→模式映射、HTML 走 html-sandbox、zip 走 download-only

## 交付格式
1. 改动文件清单（每个文件的 `文件:行号` 与一句话说明）
2. 上面 5 条门禁的真实输出（尾部几行）
3. 与计划的任何偏离 + 原因
4. 你没能验证的部分，明确写出来

## 硬性禁止
- **不要 `git commit` / `git add` / push**
- 不要为了让测试变绿而删测试或放宽断言
- 不要把 50 MiB 文件读进内存
