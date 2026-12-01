import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  classifyAttachmentRenderMode, inferMimeFromPath, isPreviewableMode, shouldAutoLoadPreview, workspaceMediaPath,
} from '../src/services/mediaPreviewPolicy.ts'
import { readMediaBlob } from '../src/services/mediaPreviewBytes.ts'

test('附件后缀映射到标准 MIME 和渲染模式', () => {
  const cases = [
    ['png', 'image/png', 'image'], ['jpg', 'image/jpeg', 'image'], ['jpeg', 'image/jpeg', 'image'],
    ['gif', 'image/gif', 'image'], ['webp', 'image/webp', 'image'], ['bmp', 'image/bmp', 'image'],
    ['avif', 'image/avif', 'image'], ['heic', 'image/heic', 'image'], ['svg', 'image/svg+xml', 'svg'],
    ['pdf', 'application/pdf', 'pdf'], ['html', 'text/html', 'html-sandbox'], ['htm', 'text/html', 'html-sandbox'],
    ['txt', 'text/plain', 'text'], ['log', 'text/plain', 'text'], ['md', 'text/markdown', 'text'],
    ['csv', 'text/csv', 'text'], ['json', 'application/json', 'text'],
    ['mp4', 'video/mp4', 'video'], ['m4v', 'video/mp4', 'video'], ['webm', 'video/webm', 'video'],
    ['mov', 'video/quicktime', 'video'], ['mp3', 'audio/mpeg', 'audio'], ['wav', 'audio/wav', 'audio'],
    ['ogg', 'audio/ogg', 'audio'], ['m4a', 'audio/mp4', 'audio'], ['zip', 'application/zip', 'download-only'],
    ['docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'download-only'],
    ['xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'download-only'],
    ['pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'download-only'],
    ['exe', 'application/octet-stream', 'download-only'],
  ]
  for (const [ext, mime, mode] of cases) {
    const path = `C:\\Work.dir\\Attachment.${ext.toUpperCase()}`
    assert.equal(inferMimeFromPath(path), mime, ext)
    assert.equal(classifyAttachmentRenderMode(path, 'application/octet-stream'), mode, ext)
    assert.equal(shouldAutoLoadPreview(mode), mode === 'image' || mode === 'svg')
    assert.equal(isPreviewableMode(mode), mode !== 'download-only')
  }
  assert.equal(inferMimeFromPath('/a.png/readme'), 'application/octet-stream')
  assert.equal(classifyAttachmentRenderMode('report.html', 'text/plain'), 'html-sandbox')
  assert.equal(classifyAttachmentRenderMode('label', 'text/html; charset=utf-8'), 'html-sandbox')
  assert.equal(classifyAttachmentRenderMode('payload.zip', 'image/png'), 'download-only')
})

test('工作区相对附件按会话目录解析', () => {
  assert.equal(workspaceMediaPath('./out/file.pdf', '/projects/chat'), '/projects/chat/./out/file.pdf')
  assert.equal(workspaceMediaPath('D:\\other\\file.pdf', 'C:\\work'), 'D:\\other\\file.pdf')
  assert.equal(workspaceMediaPath('~/out/file.pdf'), '~/out/file.pdf')
  assert.equal(workspaceMediaPath('out/file.pdf'), undefined)
})

test('声明长度超限时取消响应，长度未知时同样执行上限', async () => {
  let cancelled = 0
  const measured = new Response(new ReadableStream({ cancel() { cancelled += 1 } }), {
    headers: { 'Content-Length': '5' },
  })
  await assert.rejects(readMediaBlob(measured, { maxBytes: 4, tooLargeMessage: 'too big' }), /too big/)
  assert.equal(cancelled, 1)
  const streamed = new Response(new ReadableStream({
    start(controller) { controller.enqueue(Uint8Array.of(1, 2, 3, 4, 5)) },
    cancel() { cancelled += 1 },
  }))
  await assert.rejects(readMediaBlob(streamed, { maxBytes: 4 }), /50 MiB/)
  assert.equal(cancelled, 2)
})

test('Tauri 生产和开发 CSP 允许媒体及 blob frame，保持脚本限制', () => {
  const { app } = JSON.parse(readFileSync(new URL('../src-tauri/tauri.conf.json', import.meta.url), 'utf8'))
  for (const csp of [app.security.csp, app.security.devCsp]) {
    assert.equal(csp['media-src'], "'self' blob: data:")
    assert.equal(csp['frame-src'], "'self' blob:")
    const directives = Object.values(csp).flatMap(value => value.split(/\s+/))
    assert.ok(!directives.includes('*'))
    assert.ok(!directives.includes("'unsafe-eval'"))
    assert.ok(!csp['script-src']?.includes("'unsafe-inline'"))
  }
})

test('HTML 预览使用空 sandbox 和独立 CSP', () => {
  const thread = readFileSync(new URL('../src/components/chat/AgentChatThread.vue', import.meta.url), 'utf8')
  assert.match(thread, /<iframe\s+sandbox=""\s+:srcdoc="lightboxHtmlDoc"\s+referrerpolicy="no-referrer"/)
  assert.match(thread, /default-src 'none'; img-src data: blob:/)
  assert.doesNotMatch(thread, /sandbox="[^"]*allow-scripts/)
})
