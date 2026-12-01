import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'
import { androidInvoke, isAndroidLocal, AndroidLocalError } from '../desktop/androidLocal'
import type { MediaBlob } from './mediaPreviewBytes'
import { MEDIA_MEMORY_MAX_BYTES } from './mediaPreviewPolicy'

const ANDROID_NATIVE_SAVE_MAX_BYTES = 32 * 1024 * 1024

export async function saveBlobToDevice(blob: Blob, filename: string): Promise<string> {
  const name = filename.trim() || 'download'
  if (isAndroidLocal()) {
    const bytes = new Uint8Array(await blob.arrayBuffer())
    // Non-final chunks must contain complete Base64 groups so padding only appears at the end.
    const chunkSize = 3 * 8192
    const chunks: string[] = []
    for (let offset = 0; offset < bytes.length; offset += chunkSize) {
      chunks.push(btoa(String.fromCharCode(...bytes.subarray(offset, offset + chunkSize))))
    }
    const result = await androidInvoke<{ saved: boolean; displayPath: string }>(
      'android_save_attachment', { name, base64: chunks.join('') },
    )
    if (result.saved !== true) throw new Error('下载失败')
    return result.displayPath
  }

  if (isTauri()) {
    const bytes = new Uint8Array(await blob.arrayBuffer())
    // 走 base64：IPC 会把 number[] 序列化成 JSON，20MB 文件会膨胀到 ~60MB 文本导致卡死
    let binary = ''
    const chunkSize = 0x8000
    for (let offset = 0; offset < bytes.length; offset += chunkSize) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize))
    }
    const displayPath = await invoke<string>('save_download_file_b64', {
      name,
      base64: btoa(binary),
    })
    return displayPath
  }

  downloadBlobInBrowser(blob, name)
  return name
}

function clickDownloadLink(url: string, name: string) {
  const link = document.createElement('a')
  try {
    link.href = url
    link.download = name
    document.body.appendChild(link)
    link.click()
  } finally {
    link.remove()
  }
}

function downloadBlobInBrowser(blob: Blob, name: string, dispose?: () => void) {
  const url = URL.createObjectURL(blob)
  try {
    clickDownloadLink(url, name)
  } finally {
    // Give the user agent time to acquire the disk-backed file before cleanup.
    setTimeout(() => {
      URL.revokeObjectURL(url)
      dispose?.()
    }, dispose ? 60_000 : 1000)
  }
}

async function downloadBlobInDesktop(blob: Blob, name: string): Promise<string> {
  const url = URL.createObjectURL(blob)
  let unlisten: UnlistenFn | undefined
  let timeout: ReturnType<typeof setTimeout> | undefined
  try {
    let finish: (path?: string | null) => void
    const completed = new Promise<string | null | undefined>(resolve => { finish = resolve })
    unlisten = await listen<{ url: string; displayPath: string | null }>('fleet-media-download-finished', ({ payload }) => {
      if (payload.url === url) finish(payload.displayPath)
    })
    timeout = setTimeout(() => finish(), 60_000)
    clickDownloadLink(url, name)
    const path = await completed
    if (!path) throw new Error('无法保存此附件')
    return path
  } finally {
    if (timeout) clearTimeout(timeout)
    unlisten?.()
    URL.revokeObjectURL(url)
  }
}

/** Save small native attachments through the existing command and large ones through WebView download. */
export async function saveMediaDownload(media: MediaBlob, filename: string): Promise<string | undefined> {
  const { blob, dispose } = media
  const android = isAndroidLocal()
  const nativeLimit = android ? ANDROID_NATIVE_SAVE_MAX_BYTES : MEDIA_MEMORY_MAX_BYTES
  if (blob.size <= nativeLimit && (android || isTauri())) {
    try {
      return await saveBlobToDevice(blob, filename)
    } finally {
      dispose?.()
    }
  }
  const name = filename.trim() || 'download'
  const download = blob.slice(0, blob.size, 'application/octet-stream')
  if (android) {
    dispose?.()
    throw new Error('当前 Android 客户端只能直接保存 32 MiB 以内的附件，请使用桌面客户端或节点外链')
  }
  if (isTauri()) {
    try {
      return await downloadBlobInDesktop(download, name)
    } finally {
      dispose?.()
    }
  }
  try {
    downloadBlobInBrowser(download, name, dispose)
  } catch (error) {
    dispose?.()
    throw error
  }
}

export async function openSavedDownload(record: { name: string; displayPath?: string }): Promise<void> {
  if (isAndroidLocal()) {
    try {
      await androidInvoke<boolean>('android_open_download', {
        name: record.name,
        displayPath: record.displayPath,
      })
    } catch (error) {
      if (error instanceof AndroidLocalError) {
        if (error.code === 'download_missing') {
          throw new Error('文件已被移动或删除')
        }
        if (error.code === 'no_viewer') {
          throw new Error('没有能打开这种文件的应用')
        }
      }
      const message = error instanceof Error ? error.message : String(error || '')
      if (message.includes('download_missing')) {
        throw new Error('文件已被移动或删除')
      }
      if (message.includes('no_viewer')) {
        throw new Error('没有能打开这种文件的应用')
      }
      throw error instanceof Error ? error : new Error(message || '打开失败')
    }
    return
  }

  if (isTauri()) {
    if (!record.displayPath) {
      throw new Error('文件已被移动或删除')
    }
    try {
      await invoke('open_saved_path', { path: record.displayPath })
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error || '')
      if (message.includes('path_missing')) {
        throw new Error('文件已被移动或删除')
      }
      throw error instanceof Error ? error : new Error(message || '打开失败')
    }
    return
  }

  throw new Error('仅客户端支持打开已下载文件')
}
