<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../../api/client'
import { isAndroidLocal } from '../../desktop/androidLocal'
import { decodeBase64Url } from '../../services/blobTransfer'
import type { InlineMediaAttachment } from '../../services/messageSegments'
import { openSavedDownload, saveMediaDownload } from '../../services/saveDownload'
import { addDownload, isRecordOpenable, readDownloads, type DownloadRecord } from '../../services/downloadHistory'
import { percentOf, type DownloadProgressState } from '../../services/downloadProgress'
import { readMediaBlob, type MediaBlob, type MediaProgress } from '../../services/mediaPreviewBytes'
import {
  classifyAttachmentRenderMode, HTML_SANDBOX_MAX_BYTES, HTML_TOO_LARGE_MESSAGE, MEDIA_MEMORY_MAX_BYTES,
  PREVIEW_MAX_BYTES, shouldAutoLoadPreview, TEXT_INLINE_MAX_BYTES, workspaceMediaPath, type AttachmentPreview,
} from '../../services/mediaPreviewPolicy'
import { useFleetStore } from '../../stores/fleet'
import type { ArtifactRef } from '../../types/fleet'
import DownloadRing from './DownloadRing.vue'
import OpusIcon from '../ui/OpusIcon.vue'
import { openExternal } from '../../utils/openExternal'
import { formatBytes } from './providerMeta'

const props = defineProps<{
  attachment: InlineMediaAttachment
  compact?: boolean
  sessionKey?: string
  nodeId?: string
  workspaceCwd?: string
  hermesMedia?: boolean
  streaming?: boolean
  inboxNote?: boolean
}>()

const emit = defineEmits<{
  previewMedia: [preview: AttachmentPreview]
  openFile: [path: string]
  handoff: [artifact: ArtifactRef]
  status: [message: string]
}>()

const fleet = useFleetStore()
const downloading = ref(false)
const downloadState = ref<DownloadProgressState | null>(null)
const savedDownload = ref<DownloadRecord>()
const previewFailed = ref(false)
const loadingPreview = ref(false)
const previewProgress = ref<number | null>(null)
const imageButton = ref<HTMLButtonElement | null>(null)
const thumbnail = shallowRef<{ url: string; dispose: () => void }>()
const mediaError = ref('')
let previewController: AbortController | undefined
let mounted = true
onBeforeUnmount(() => { mounted = false })

const hermesReference = computed(() => props.hermesMedia && !props.inboxNote
  && !props.attachment.artifact && !props.attachment.url ? props.attachment.filePath : undefined)
const workspacePath = computed(() => !hermesReference.value ? props.attachment.filePath : undefined)
const inboxPath = computed(() => workspacePath.value
  ? workspaceMediaPath(workspacePath.value, props.workspaceCwd) : undefined)
const directUrl = computed(() => props.attachment.url || (props.attachment.artifact
  && fleet.imagePreviewByArtifactId[props.attachment.artifact.artifactId]) || '')
const mode = computed(() => classifyAttachmentRenderMode(props.attachment.fileName,
  directUrl.value.match(/^data:([^;,]+)/i)?.[1] || props.attachment.mime))
const imageMode = computed(() => shouldAutoLoadPreview(mode.value))
const effectiveUrl = computed(() => thumbnail.value?.url || directUrl.value)
const canPreview = computed(() => mode.value !== 'download-only'
  && Boolean(hermesReference.value || workspacePath.value || directUrl.value || props.attachment.artifact))

const subLabel = computed(() => {
  if (mediaError.value) return mediaError.value
  const parts: string[] = []
  if (props.attachment.sizeBytes) parts.push(formatBytes(props.attachment.sizeBytes))
  if (props.attachment.artifact) parts.push('AES-256-GCM')
  else if (props.attachment.mime && props.attachment.mime !== 'application/octet-stream') parts.push(props.attachment.mime)
  else if (workspacePath.value) parts.push(workspacePath.value)
  return parts.join(' · ') || '文件附件'
})

onMounted(() => {
  const hit = readDownloads().find(record => record.name === props.attachment.fileName
    && (record.displayPath || isRecordOpenable(record)))
  if (hit) {
    savedDownload.value = hit
    downloadState.value = { phase: 'done', percent: 100, loaded: hit.sizeBytes, total: hit.sizeBytes }
  }
})

function wrapMediaUrl(media: MediaBlob) {
  let url: string
  try {
    url = URL.createObjectURL(media.blob)
  } catch (error) {
    media.dispose?.()
    throw error
  }
  return {
    url,
    dispose: () => {
      URL.revokeObjectURL(url)
      media.dispose?.()
    },
  }
}

async function fetchPreview(signal: AbortSignal): Promise<MediaBlob & { url?: string }> {
  const onProgress = (p: MediaProgress) => { previewProgress.value = percentOf(p.loaded, p.total) }
  if (hermesReference.value && props.sessionKey) {
    const media = await fleet.readHermesAttachment(props.sessionKey, hermesReference.value, 'preview', signal, onProgress)
    if (media.kind === 'external') throw new Error('该文件由外链提供，请点击下载')
    return media
  }
  const htmlPreview = mode.value === 'html-sandbox'
  if (directUrl.value) return readDirectMedia(directUrl.value, signal, htmlPreview)
  if (props.attachment.artifact) {
    return fleet.readArtifactAttachment(props.attachment.artifact, signal,
      htmlPreview ? HTML_SANDBOX_MAX_BYTES : PREVIEW_MAX_BYTES)
  }
  if (props.nodeId && inboxPath.value) return fleet.fetchInboxPreview(props.nodeId, inboxPath.value, { sessionKey: props.sessionKey, signal, onProgress })
  throw new ApiError(404, '无法在当前客户端预览该文件')
}

function previewMessage(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 413) return '文件超过大小上限，请检查附件大小'
    if (error.status === 415) return '此文件仅支持下载'
  }
  return error instanceof Error ? error.message : '附件预览失败，请下载后查看'
}

function setImageError() {
  previewFailed.value = true
  mediaError.value = props.attachment.mime === 'image/heic' || /\.heic$/i.test(props.attachment.fileName)
    ? '当前客户端无法显示 HEIC，请下载查看'
    : '无法显示图片，请下载查看'
}

async function loadThumbnail() {
  if (previewController || effectiveUrl.value) return
  const controller = new AbortController()
  previewController = controller
  loadingPreview.value = true
  try {
    const media = await fetchPreview(controller.signal)
    if (controller.signal.aborted) {
      media.dispose?.()
      return
    }
    thumbnail.value = media.url && media.dispose ? { url: media.url, dispose: media.dispose } : wrapMediaUrl(media)
    previewFailed.value = false
    mediaError.value = ''
  } catch (error) {
    if (!controller.signal.aborted && !(error instanceof ApiError && error.status === 404)) {
      mediaError.value = previewMessage(error)
    }
  } finally {
    if (previewController === controller) {
      previewController = undefined
      loadingPreview.value = false
    }
  }
}

watch([
  imageButton, imageMode, hermesReference, inboxPath, () => props.nodeId,
  () => props.sessionKey, () => props.attachment.id, () => props.streaming,
], ([button, autoLoad, , , , , , streaming], _previous, onCleanup) => {
  mediaError.value = ''
  previewFailed.value = false
  let observer: IntersectionObserver | undefined
  onCleanup(() => {
    observer?.disconnect()
    previewController?.abort()
    previewController = undefined
    loadingPreview.value = false
    previewProgress.value = null
    thumbnail.value?.dispose()
    thumbnail.value = undefined
  })
  if (!autoLoad || !button || streaming || !canPreview.value || effectiveUrl.value) return
  if (typeof IntersectionObserver === 'undefined') {
    void loadThumbnail()
    return
  }
  observer = new IntersectionObserver(entries => {
    if (!entries.some(entry => entry.isIntersecting)) return
    observer?.disconnect()
    void loadThumbnail()
  })
  observer.observe(button)
}, { immediate: true })

async function openPreview() {
  const renderMode = mode.value
  if (renderMode === 'download-only' || loadingPreview.value) return
  const path = workspacePath.value
  if (renderMode === 'text' && path && !props.inboxNote) {
    emit('openFile', path)
    return
  }
  const { artifact, fileName, sizeBytes } = props.attachment
  const preview: AttachmentPreview = {
    mode: renderMode, title: fileName, download: handleDownload,
    handoff: artifact && !props.compact ? () => emit('handoff', artifact) : undefined,
  }
  if (renderMode === 'pdf' && isAndroidLocal()) {
    emit('previewMedia', { ...preview, notice: 'Android 内置视图无法预览 PDF，请下载后用系统应用打开' })
    return
  }
  if (renderMode === 'html-sandbox' && sizeBytes && sizeBytes > HTML_SANDBOX_MAX_BYTES) {
    emit('previewMedia', { ...preview, notice: HTML_TOO_LARGE_MESSAGE })
    return
  }

  const controller = new AbortController()
  const session = props.sessionKey
  if (imageMode.value) {
    await loadThumbnail()
    if (!mounted || session !== props.sessionKey || renderMode !== mode.value) return
    if (path && !effectiveUrl.value && !mediaError.value) {
      emit('openFile', path)
      return
    }
    emit('previewMedia', {
      ...preview, src: previewFailed.value ? undefined : effectiveUrl.value,
      notice: previewFailed.value || !effectiveUrl.value ? mediaError.value || '无法预览此图片' : undefined,
    })
    return
  }

  previewController = controller
  loadingPreview.value = true
  mediaError.value = ''
  let media: (MediaBlob & { url?: string }) | undefined
  try {
    media = await fetchPreview(controller.signal)
    if (controller.signal.aborted) return
    if (renderMode === 'html-sandbox') {
      if (media.blob.size > HTML_SANDBOX_MAX_BYTES) throw new Error(HTML_TOO_LARGE_MESSAGE)
      preview.text = await media.blob.text()
    } else if (renderMode === 'text') {
      preview.text = await media.blob.slice(0, TEXT_INLINE_MAX_BYTES).text()
      if (media.blob.size > TEXT_INLINE_MAX_BYTES) preview.notice = '仅显示前 512 KiB，可下载完整文件'
    } else {
      if (renderMode === 'pdf' && (media.blob.type.split(';', 1)[0] !== 'application/pdf'
        || !(await media.blob.slice(0, 1024).text()).includes('%PDF-'))) {
        throw new Error('无法识别 PDF 文件，请下载后查看')
      }
      const resource = media.url && media.dispose ? { url: media.url, dispose: media.dispose } : wrapMediaUrl(media)
      preview.src = resource.url
      preview.dispose = resource.dispose
      media = undefined
    }
    if (controller.signal.aborted) preview.dispose?.()
    else emit('previewMedia', preview)
  } catch (error) {
    if (controller.signal.aborted) return
    if (error instanceof ApiError && error.status === 404 && path) {
      emit('openFile', path)
    } else {
      mediaError.value = previewMessage(error)
      emit('previewMedia', { ...preview, notice: mediaError.value })
    }
  } finally {
    media?.dispose?.()
    if (previewController === controller) {
      previewController = undefined
      loadingPreview.value = false
      previewProgress.value = null
    }
  }
}

async function readDirectMedia(url: string, signal?: AbortSignal, htmlPreview = false): Promise<MediaBlob> {
  // Tauri allows these URLs as image sources, but its CSP blocks fetching them.
  const dataUrl = /^data:([^,]*),/i.exec(url)
  const maxBytes = htmlPreview ? HTML_SANDBOX_MAX_BYTES : MEDIA_MEMORY_MAX_BYTES
  if (dataUrl) {
    const sizeError = htmlPreview ? HTML_TOO_LARGE_MESSAGE : '内嵌文件超过大小上限'
    if (url.length - dataUrl[0].length > maxBytes * 3) throw new Error(sizeError)
    const metadata = dataUrl[1]
    const payloadStart = dataUrl[0].length
    const fragmentStart = url.indexOf('#', payloadStart)
    const payload = url.slice(payloadStart, fragmentStart === -1 ? undefined : fragmentStart)
    const type = metadata.replace(/;base64$/i, '') || 'text/plain;charset=US-ASCII'
    if (/;base64$/i.test(metadata)) {
      const decoded = decodeURIComponent(payload)
      if (decoded.length > Math.ceil(maxBytes / 3) * 4) throw new Error(sizeError)
      const bytes = decodeBase64Url(decoded)
      if (bytes.length > maxBytes) throw new Error(sizeError)
      return { blob: new Blob([bytes], { type }) }
    }
    if (payload.length > maxBytes) throw new Error(sizeError)
    const bytes = new TextEncoder().encode(payload)
    let length = 0
    for (let i = 0; i < bytes.length; i += 1) {
      if (bytes[i] === 0x25 && i + 2 < bytes.length) {
        const hex = String.fromCharCode(bytes[i + 1], bytes[i + 2])
        if (/^[\da-f]{2}$/i.test(hex)) {
          bytes[length++] = Number.parseInt(hex, 16)
          i += 2
          continue
        }
      }
      bytes[length++] = bytes[i]
    }
    if (length > maxBytes) throw new Error(sizeError)
    return { blob: new Blob([bytes.subarray(0, length)], { type }) }
  }
  const response = await fetch(url, { signal })
  if (!response.ok) throw new Error('下载失败')
  return readMediaBlob(response, htmlPreview
    ? { maxBytes: HTML_SANDBOX_MAX_BYTES, tooLargeMessage: HTML_TOO_LARGE_MESSAGE }
    : undefined)
}

const cardClickable = computed(() => !imageMode.value && (
  downloadState.value?.phase === 'done' || Boolean(workspacePath.value && canPreview.value)
))

function handleCardClick() {
  if (!cardClickable.value) return
  if (downloadState.value?.phase === 'done') void handleOpenSaved()
  else void openPreview()
}

async function handleOpenSaved() {
  const record = savedDownload.value
  if (!record) {
    await openSavedDownload({ name: props.attachment.fileName }).catch(error => emit('status', error.message))
    return
  }
  try {
    if (isRecordOpenable(record)) await openExternal(record.url!)
    else await openSavedDownload({ name: record.name, displayPath: record.displayPath })
  } catch (error) {
    const message = error instanceof Error ? error.message : '打开失败'
    if (message.includes('移动') || message.includes('删除')) {
      savedDownload.value = undefined
      downloadState.value = null
    }
    emit('status', message)
  }
}

async function handleDownload() {
  if (downloading.value) return
  const { artifact, fileName, filePath } = props.attachment
  const reference = hermesReference.value
  downloading.value = true
  downloadState.value = { phase: 'downloading', percent: null, loaded: 0, total: null }
  const onProgress = ({ loaded, total }: MediaProgress) => {
    downloadState.value = { phase: 'downloading', percent: percentOf(loaded, total), loaded, total }
  }
  const markSaved = (sizeBytes: number, displayPath: string) => {
    const [record] = addDownload({
      name: fileName, sizeBytes, channel: 'relay', status: 'saved', displayPath, sessionKey: props.sessionKey,
    })
    savedDownload.value = record
    downloadState.value = { phase: 'done', percent: 100, loaded: sizeBytes, total: sizeBytes }
    emit('status', isAndroidLocal() ? '已保存到 Download/Studiolo' : `已保存 ${fileName}`)
  }
  try {
    if (artifact) {
      await fleet.downloadArtifactToBrowser(artifact, path => markSaved(artifact.plaintextSize, path))
      if (!savedDownload.value) {
        downloadState.value = null
        emit('status', `已交给下载器 ${fileName}`)
      }
      return
    }
    let media: MediaBlob | undefined
    if (reference) {
      if (!props.sessionKey) throw new Error('找不到附件所属的 Hermes 会话')
      const result = await fleet.readHermesAttachment(props.sessionKey, reference, 'download', undefined, onProgress)
      if (result.kind === 'external') {
        await openExternal(result.url)
        const [record] = addDownload({
          name: result.fileName || fileName, sizeBytes: result.sizeBytes ?? 0,
          channel: 'external', status: 'handed_off', url: result.url, expiresAt: result.expiresAt,
          sessionKey: props.sessionKey,
        })
        savedDownload.value = record
        downloadState.value = { phase: 'done', percent: 100, loaded: record.sizeBytes, total: record.sizeBytes }
        emit('status', `已交给下载器 ${fileName}`)
        return
      }
      media = result
    } else if (directUrl.value) {
      try {
        media = await readDirectMedia(directUrl.value)
      } catch (error) {
        if (!/^https?:\/\//i.test(directUrl.value) || isAndroidLocal()) throw error
        await openExternal(directUrl.value)
        downloadState.value = null
        emit('status', `已交给下载器 ${fileName}`)
        return
      }
    } else if (props.nodeId && inboxPath.value) {
      try {
        media = await fleet.fetchInboxPreview(props.nodeId, inboxPath.value, { sessionKey: props.sessionKey, download: true, onProgress })
      } catch (error) {
        if (!(error instanceof ApiError && [0, 404, 415].includes(error.status))) throw error
      }
    }

    if (media) {
      const size = media.blob.size
      downloadState.value = { phase: 'saving', percent: 100, loaded: size, total: size }
      const displayPath = await saveMediaDownload(media, fileName)
      if (displayPath) markSaved(size, displayPath)
      else {
        downloadState.value = null
        emit('status', `已交给下载器 ${fileName}`)
      }
    } else if (filePath && fleet.downloadWorkspaceFile(filePath, props.sessionKey, displayPath =>
      markSaved(props.attachment.sizeBytes ?? 0, displayPath))) {
      downloadState.value = null
      emit('status', `正在请求节点下载 ${fileName}`)
    } else {
      throw new Error('当前节点无法下载此文件')
    }
  } catch (error) {
    downloadState.value = { phase: 'failed', percent: null, loaded: 0, total: null }
    emit('status', previewMessage(error))
  } finally {
    downloading.value = false
  }
}
</script>

<template>
  <div
    :class="[imageMode ? 'inline-att-img-card' : 'inline-att-file-card', { 'is-clickable': cardClickable }]"
    :data-pressable="cardClickable ? '' : undefined"
    @click="handleCardClick"
  >
    <button
      v-if="imageMode"
      ref="imageButton"
      type="button"
      class="inline-att-img-btn"
      :aria-label="`预览图片：${attachment.fileName}`"
      :disabled="loadingPreview"
      @click.stop="openPreview"
    >
      <img
        v-if="effectiveUrl && !previewFailed"
        :src="effectiveUrl"
        :alt="attachment.fileName"
        loading="lazy"
        class="inline-att-img"
        @error="setImageError"
      />
      <span v-else class="inline-att-img-placeholder">
        <OpusIcon name="file" />
        {{ loadingPreview ? '正在加载图片…' : mediaError || attachment.fileName }}
      </span>
    </button>
    <div :class="imageMode ? 'inline-att-img-bar' : 'inline-att-file-body'">
      <div v-if="!imageMode" class="inline-att-file-ic">
        <OpusIcon name="file" />
      </div>
      <div class="inline-att-file-copy">
        <div class="inline-att-name" :title="workspacePath || attachment.fileName">{{ attachment.fileName }}</div>
        <div v-if="!imageMode" class="inline-att-sub">{{ subLabel }}</div>
      </div>
      <button
        v-if="!imageMode && canPreview"
        type="button"
        class="btn btn-subtle btn-sm"
        :disabled="loadingPreview"
        @click.stop="openPreview"
      >{{ loadingPreview ? previewProgress === null ? '加载中' : `${previewProgress}%` : '预览' }}</button>
      <button
        v-if="attachment.artifact && !compact && !imageMode"
        type="button"
        class="btn btn-subtle btn-sm"
        title="将此加密文件交接给其他节点"
        @click.stop="emit('handoff', attachment.artifact)"
      >@Handoff</button>
      <button
        type="button"
        class="btn btn-ghost btn-sm inline-att-dl-btn"
        :disabled="downloading"
        :aria-label="`下载 ${attachment.fileName}`"
        :title="`下载 ${attachment.fileName}`"
        @click.stop="downloadState?.phase === 'done' ? handleOpenSaved() : handleDownload()"
      >
        <template v-if="downloadState?.phase === 'downloading' || downloadState?.phase === 'saving'">
          <DownloadRing :percent="downloadState.percent" :phase="downloadState.phase" :size="15" />
          <span>{{ downloadState.phase === 'saving' ? '保存中' : (downloadState.percent !== null ? `${downloadState.percent}%` : '下载中') }}</span>
        </template>
        <template v-else-if="downloadState?.phase === 'done'">
          <DownloadRing :percent="100" phase="done" :size="15" />
          <span>{{ savedDownload?.channel === 'external' ? '已交给下载器' : '已保存' }}</span>
        </template>
        <template v-else-if="downloadState?.phase === 'failed'">
          <DownloadRing :percent="null" phase="failed" :size="15" />
          <span>重试</span>
        </template>
        <template v-else>
          <OpusIcon name="download" />
          <span>下载</span>
        </template>
      </button>
    </div>
  </div>
</template>

<style scoped>
.inline-att-img-card {
  display: flex;
  flex-direction: column;
  width: fit-content;
  max-width: min(360px, 100%);
  margin: 6px 0;
  border: 1px solid var(--line-strong);
  border-radius: 12px;
  overflow: hidden;
  background: var(--surface-2);
  box-shadow: var(--shadow-1);
}
.inline-att-img-btn {
  position: relative;
  display: block;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: zoom-in;
  line-height: 0;
}
.inline-att-img {
  display: block;
  max-width: 100%;
  max-height: 240px;
  width: auto;
  height: auto;
  object-fit: contain;
}
.inline-att-img-placeholder {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  line-height: 1.4;
  overflow-wrap: anywhere;
  color: var(--text-3);
}
.inline-att-img-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 10px;
  border-top: 1px solid var(--line);
  background: var(--solid);
  color: var(--text);
}
.inline-att-file-card {
  display: flex;
  align-items: center;
  gap: 10px;
  width: min(380px, 100%);
  margin: 6px 0;
  padding: 9px 12px;
  border: 1px solid var(--line-strong);
  border-radius: 12px;
  background: color-mix(in srgb, var(--surface-2) 85%, var(--solid));
  color: var(--text);
}
.inline-att-file-card.is-clickable {
  cursor: pointer;
}
.inline-att-file-card.is-clickable:hover {
  border-color: var(--accent-line);
}
.inline-att-file-body {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
}
.inline-att-file-ic {
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: var(--accent-soft);
  color: var(--accent);
  flex: none;
}
.inline-att-file-ic .i {
  width: 18px;
  height: 18px;
}
.inline-att-file-copy {
  flex: 1;
  min-width: 0;
  display: grid;
  gap: 2px;
}
.inline-att-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: calc(12.5px * var(--fs));
  font-weight: 560;
  color: var(--text);
}
.inline-att-sub {
  overflow-wrap: anywhere;
  font-size: calc(11px * var(--fs));
  color: var(--text-3);
}
.inline-att-dl-btn {
  flex: none;
  height: 28px;
  padding: 0 9px;
  font-size: calc(11.5px * var(--fs));
}
</style>
