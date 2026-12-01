const MEDIA_TEMP_DIRECTORY = 'fleet-media-preview'

export type MediaTempCommand =
  | { type: 'open'; directory: string; name: string }
  | { type: 'write'; chunk: Uint8Array<ArrayBuffer> }
  | { type: 'close' }

interface MediaFileWriter {
  write(chunk: Uint8Array<ArrayBuffer>): Promise<void>
  close(): Promise<void>
  abort(): Promise<void>
}

async function openWorkerWriter(name: string): Promise<MediaFileWriter> {
  // Older WKWebViews implement OPFS writes only through a worker access handle.
  const worker = new Worker(new URL('./mediaPreviewFile.worker.ts', import.meta.url), { type: 'module' })
  let failed = false
  async function send(command: MediaTempCommand): Promise<void> {
    if (failed) throw new Error('写入附件临时文件失败')
    await new Promise<void>((resolve, reject) => {
      const fail = () => reject(new Error('写入附件临时文件失败'))
      worker.onmessage = ({ data }) => {
        if (data === true) resolve()
        else fail()
      }
      worker.onerror = () => { failed = true; fail() }
      worker.onmessageerror = fail
      worker.postMessage(command)
    })
  }
  try {
    await send({ type: 'open', directory: MEDIA_TEMP_DIRECTORY, name })
  } catch (error) {
    worker.terminate()
    throw error
  }
  async function stop() {
    try {
      await send({ type: 'close' })
    } finally {
      worker.terminate()
    }
  }
  return { write: chunk => send({ type: 'write', chunk }), close: stop, abort: stop }
}

export async function createMediaTempFile() {
  try {
    const storage = await navigator.storage.getDirectory()
    const dir = await storage.getDirectoryHandle(MEDIA_TEMP_DIRECTORY, { create: true })
    const name = crypto.randomUUID()
    const handle = await dir.getFileHandle(name, { create: true })
    const dispose = () => { void dir.removeEntry(name).catch(() => {}) }
    try {
      const writer = typeof handle.createWritable === 'function'
        ? await handle.createWritable()
        : await openWorkerWriter(name)
      return { handle, writer, dispose }
    } catch (error) {
      dispose()
      throw error
    }
  } catch {
    throw new Error('当前客户端无法暂存大文件，请使用支持本地文件存储的客户端或节点外链')
  }
}
