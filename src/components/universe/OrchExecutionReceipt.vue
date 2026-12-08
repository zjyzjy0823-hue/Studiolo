<script setup lang="ts">
import type { OrchRunProjection } from './universeModel'

defineProps<{
  receipt: NonNullable<OrchRunProjection['tasks'][number]['execution']>
}>()
</script>

<template>
  <details class="orch-execution">
    <summary>第 {{ receipt.attempt }} 次执行 · {{ receipt.cwd ? '已记录工作目录' : '没有工作目录回执' }}</summary>
    <dl>
      <dt>状态</dt><dd>{{ receipt.status }}</dd>
      <dt v-if="receipt.errorCode">错误</dt><dd v-if="receipt.errorCode">{{ receipt.errorCode }}</dd>
      <dt v-if="receipt.cwd">实际执行目录</dt><dd v-if="receipt.cwd">{{ receipt.cwd }}</dd>
      <dt v-if="receipt.worktreePath">工作树</dt><dd v-if="receipt.worktreePath">{{ receipt.worktreePath }}</dd>
      <dt v-if="receipt.baseSha">基线提交</dt><dd v-if="receipt.baseSha">{{ receipt.baseSha }}</dd>
    </dl>
  </details>
</template>

<style scoped>
.orch-execution {
  flex: 0 0 100%;
  min-width: 0;
  color: var(--muted);
  font-size: 0.75rem;
}
summary { cursor: pointer; }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 3px 8px; margin: 5px 0 0; }
dd { margin: 0; overflow-wrap: anywhere; user-select: text; }
</style>
