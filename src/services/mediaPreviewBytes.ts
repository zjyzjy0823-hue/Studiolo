import { createMediaTempFile } from './mediaPreviewFile.ts'
import { shouldReport } from './downloadProgress.ts'
import { MEDIA_MEMORY_MAX_BYTES, PREVIEW_MAX_BYTES } from './mediaPreviewPolicy.ts'

export interface MediaBlob {
  blob: Blob
  dispose?: () => void
}

export interface MediaProgress {
  loaded: number
  total: number | null
}

/** Keep small responses in memory and spool larger responses to an origin-private file. */
export async function readMediaBlob(response: Response, options: {
  maxBytes?: number
  tooLargeMessage?: string
  onProgress?: (progress: MediaProgress) => void
} = {}): Promise<MediaBlob> {
  const { maxBytes = PREVIEW_MAX_BYTES, tooLargeMessage = '文件超过 50 MiB 上限', onProgress } = options
  const contentLength = response.headers.get('Content-Length')
  const total = contentLength && /^\d+$/.test(contentLength) ? Number(contentLength) : null
  const mime = response.headers.get('Content-Type') || ''
  if (total !== null && total > maxBytes) {
    await response.body?.cancel()
    throw new Error(tooLargeMessage)
  }
  if (!response.body) return { blob: new Blob([], { type: mime }) }

  const reader = response.body.getReader()
  const chunks: Uint8Array<ArrayBuffer>[] = []
  let disk: Awaited<ReturnType<typeof createMediaTempFile>> | undefined
  let closed = false
  let loaded = 0
  let lastReportAt = 0
  try {
    if (total !== null && total > MEDIA_MEMORY_MAX_BYTES) disk = await createMediaTempFile()
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      loaded += value.byteLength
      if (loaded > maxBytes) throw new Error(tooLargeMessage)

      const chunk = value as Uint8Array<ArrayBuffer>
      if (loaded > MEDIA_MEMORY_MAX_BYTES && !disk) {
        disk = await createMediaTempFile()
        for (const buffered of chunks) await disk.writer.write(buffered)
        chunks.length = 0
      }
      if (disk) await disk.writer.write(chunk)
      else chunks.push(chunk)

      const now = Date.now()
      if (onProgress && shouldReport(now, lastReportAt)) {
        lastReportAt = now
        onProgress({ loaded, total })
      }
    }

    onProgress?.({ loaded, total: total ?? loaded })
    if (!disk) return { blob: new Blob(chunks, { type: mime }) }
    closed = true
    await disk.writer.close()
    const file = await disk.handle.getFile()
    return { blob: file.slice(0, file.size, mime), dispose: disk.dispose }
  } catch (error) {
    await reader.cancel().catch(() => {})
    if (disk) {
      if (!closed) await disk.writer.abort().catch(() => {})
      disk.dispose()
    }
    throw error
  } finally {
    reader.releaseLock()
  }
}
