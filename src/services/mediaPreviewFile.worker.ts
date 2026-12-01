/// <reference lib="webworker" />

import type { MediaTempCommand } from './mediaPreviewFile.ts'

const worker = self as unknown as DedicatedWorkerGlobalScope
let file: FileSystemSyncAccessHandle | undefined
let offset = 0

worker.onmessage = async ({ data }: MessageEvent<MediaTempCommand>) => {
  try {
    switch (data.type) {
      case 'open': {
        const root = await worker.navigator.storage.getDirectory()
        const directory = await root.getDirectoryHandle(data.directory)
        file = await (await directory.getFileHandle(data.name)).createSyncAccessHandle()
        break
      }
      case 'write': {
        if (!file) throw new Error('Missing preview file')
        let written = 0
        while (written < data.chunk.byteLength) {
          const length = file.write(data.chunk.subarray(written), { at: offset })
          if (!length) throw new Error('Incomplete preview write')
          written += length
          offset += length
        }
        break
      }
      case 'close':
        file?.close()
        file = undefined
        break
    }
    worker.postMessage(true)
  } catch {
    file?.close()
    file = undefined
    worker.postMessage(false)
  }
}
