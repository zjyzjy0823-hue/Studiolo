<script setup lang="ts">
import { ref, watch } from 'vue'
import { listExecutionHosts, type DevWorkspaceCore } from '../../services/devWorkspaces'
import { routeBlock } from '../../services/devWorkspaceRun'

const props = defineProps<{ core: DevWorkspaceCore; projectId: string; nodeId: string }>()
const revision = ref(0)
const status = ref('')
watch(() => [props.core, props.projectId, props.nodeId, revision.value], async (_now, _before, cleanup) => {
  const request = new AbortController()
  cleanup(() => request.abort())
  const nodeId = props.nodeId
  status.value = '正在核对宿主…'
  try {
    const routes = await listExecutionHosts(props.core, props.projectId, 'opencode', { nodeId, signal: request.signal })
    if (request.signal.aborted) return
    const reason = routeBlock(routes.items.find(item => item.nodeId === nodeId), nodeId)
    status.value = reason || '常驻节点已声明支持 OpenCode 隔离派工。'
  } catch {
    if (!request.signal.aborted) status.value = '暂时无法核对宿主，不能确认可派工。'
  }
}, { immediate: true })
</script>

<template>
  <div class="host-readiness">
    <span role="status">{{ status }}</span>
    <button type="button" class="btn btn-ghost" @click="revision++">重新核对宿主</button>
  </div>
</template>

<style scoped>
.host-readiness { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; color: var(--text-2); font-size: calc(12px * var(--fs)); }
</style>
