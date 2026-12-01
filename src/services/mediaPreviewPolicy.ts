export type AttachmentRenderMode =
  | 'image' | 'svg' | 'pdf' | 'video' | 'audio' | 'html-sandbox' | 'text' | 'download-only'

export const PREVIEW_MAX_BYTES = 50 * 1024 * 1024
export const HTML_SANDBOX_MAX_BYTES = 2 * 1024 * 1024
export const TEXT_INLINE_MAX_BYTES = 512 * 1024
export const MEDIA_MEMORY_MAX_BYTES = 8 * 1024 * 1024
export const HTML_TOO_LARGE_MESSAGE = 'HTML 文件超过 2 MiB，请下载后在浏览器中查看'

const typesByExtension: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', gif: 'image/gif',
  webp: 'image/webp', bmp: 'image/bmp', avif: 'image/avif', heic: 'image/heic', svg: 'image/svg+xml',
  pdf: 'application/pdf', html: 'text/html', htm: 'text/html',
  txt: 'text/plain', log: 'text/plain', md: 'text/markdown', csv: 'text/csv', json: 'application/json',
  mp4: 'video/mp4', m4v: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime',
  mp3: 'audio/mpeg', wav: 'audio/wav', ogg: 'audio/ogg', m4a: 'audio/mp4',
  zip: 'application/zip',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
}
const downloadOnly = new Set(['zip', 'docx', 'xlsx', 'pptx'].map(ext => typesByExtension[ext]))

export function inferMimeFromPath(filePath: string): string {
  const name = filePath.split(/[/\\]/).pop() || ''
  const dot = name.lastIndexOf('.')
  const suffix = dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
  return Object.hasOwn(typesByExtension, suffix) ? typesByExtension[suffix] : 'application/octet-stream'
}

export function classifyAttachmentRenderMode(fileName: string, mime?: string): AttachmentRenderMode {
  const inferred = inferMimeFromPath(fileName)
  const declared = mime?.split(';', 1)[0].trim().toLowerCase() || ''
  if (downloadOnly.has(inferred) || downloadOnly.has(declared)) return 'download-only'
  if (inferred === 'text/html' || declared === 'text/html') return 'html-sandbox'
  if (inferred === 'image/svg+xml' || declared === 'image/svg+xml') return 'svg'
  const type = inferred === 'application/octet-stream' ? declared : inferred
  if (type.startsWith('image/')) return 'image'
  if (type.startsWith('video/')) return 'video'
  if (type.startsWith('audio/')) return 'audio'
  if (type === 'application/pdf') return 'pdf'
  if (type.startsWith('text/') || type === 'application/json') return 'text'
  return 'download-only'
}

export function shouldAutoLoadPreview(mode: AttachmentRenderMode): boolean {
  return mode === 'image' || mode === 'svg'
}

export function isPreviewableMode(mode: AttachmentRenderMode): boolean {
  return mode !== 'download-only'
}

export function workspaceMediaPath(path: string, cwd?: string): string | undefined {
  const absolute = /^(?:[/\\]|[a-z]:[/\\]|~[/\\])/i
  if (absolute.test(path)) return path
  if (!cwd || !absolute.test(cwd)) return undefined
  return `${cwd.replace(/[/\\]+$/, '')}/${path}`
}

export interface AttachmentPreview {
  mode: Exclude<AttachmentRenderMode, 'download-only'>
  title: string
  src?: string
  text?: string
  notice?: string
  download: () => Promise<void>
  handoff?: () => void
  dispose?: () => void
}
