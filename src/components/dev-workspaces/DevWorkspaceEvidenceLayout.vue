<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import OpusSegment from '../ui/OpusSegment.vue'
import { useAuthStore } from '../../stores/auth'
import {
  readWorkspaceLayout, saveWorkspaceLayout, workspaceLayoutKey, type WorkspaceLayout,
} from '../../services/devWorkspaceLayout'

const props = defineProps<{ coreOrigin: string; tenantId: string; workspaceId: string }>()
const auth = useAuthStore()
const key = computed(() => workspaceLayoutKey(
  props.coreOrigin || window.location.origin, auth.replicaAccount, props.tenantId, props.workspaceId,
))
const mode = ref<WorkspaceLayout>('stacked')
const stored = ref(false)

function localStorageIfEnabled() {
  try { return window.localStorage } catch { return undefined }
}

// Never carry an in-memory choice to a different workspace/account. No watcher writes the old choice.
watch([key, () => props.workspaceId], () => {
  const saved = readWorkspaceLayout(localStorageIfEnabled(), key.value)
  mode.value = saved.mode
  stored.value = saved.stored
}, { immediate: true, flush: 'sync' })

function select(next: WorkspaceLayout) {
  mode.value = next
  stored.value = saveWorkspaceLayout(localStorageIfEnabled(), key.value, next)
}
</script>

<template>
  <div class="ws-evidence-layout">
    <div class="ws-layout-toolbar">
      <OpusSegment role="group" aria-label="工作区布局" class="ws-layout-options">
        <button type="button" :aria-pressed="mode === 'stacked'" @click="select('stacked')">纵向</button>
        <button type="button" :aria-pressed="mode === 'split'" @click="select('split')">宽屏分栏</button>
      </OpusSegment>
      <small v-if="stored">仅保存在此设备，不同步。窄屏始终纵向。</small>
      <small v-else role="status">临时布局，离开此页后不保留。窄屏始终纵向。</small>
    </div>
    <div class="ws-layout-panes" :class="{ 'ws-layout-panes--split': mode === 'split' }">
      <div class="ws-layout-pane"><slot name="sessions" /></div>
      <div class="ws-layout-pane"><slot name="receipts" /></div>
    </div>
  </div>
</template>

<style scoped>
.ws-evidence-layout { margin-top: 12px; min-width: 0; container-type: inline-size; }
.ws-layout-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 9px; }
.ws-layout-toolbar small { color: var(--text-2); font-size: calc(12px * var(--fs)); }
.ws-layout-options { flex: none; }
.ws-layout-panes { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; }
.ws-layout-pane { min-width: 0; }
@container (min-width: 680px) {
  .ws-layout-panes--split { grid-template-columns: minmax(0, 5fr) minmax(0, 4fr); gap: 14px; }
}
</style>
