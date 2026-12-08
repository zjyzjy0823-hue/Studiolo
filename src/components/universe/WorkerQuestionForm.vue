<script setup lang="ts">
import { ref } from 'vue'
import { answerWorkerQuestion } from '../../services/orch'
import type { WorkerQuestionRef } from './universeModel'

const props = defineProps<{ id: string; summary: string; question: WorkerQuestionRef | null }>()
const emit = defineEmits<{ refresh: [] }>()
const reply = ref(''), error = ref('')
const busy = ref(false), recorded = ref(false)
async function send() {
  if (busy.value || recorded.value || !props.question || !reply.value.trim()) return
  busy.value = true
  error.value = ''
  try {
    await answerWorkerQuestion(props.id, props.question.dispatchId, props.question.requestKey, reply.value.trim())
    reply.value = ''
    recorded.value = true
    emit('refresh')
  } catch (err) {
    error.value = err instanceof Error ? err.message : '未能保存答复'
    emit('refresh')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form class="worker-question" @submit.prevent="send">
    <label>
      <span>{{ summary }}</span>
      <textarea v-if="question && !recorded" v-model="reply" maxlength="500" rows="2" required
                aria-label="给本次 Worker 尝试的答复" :disabled="busy" />
    </label>
    <small v-if="!question">提问缺少尝试标识，只能查看。</small>
    <small v-else-if="recorded" role="status">已记录答复</small>
    <button v-else type="submit" class="sp-btn" :disabled="busy || !reply.trim()">
      {{ busy ? '正在保存…' : '回复本次尝试' }}
    </button>
    <small v-if="error" role="alert">{{ error }}</small>
  </form>
</template>

<style scoped>
.worker-question { display: grid; flex: 1 0 100%; gap: .35rem; }
label { display: grid; gap: .3rem; white-space: pre-wrap; overflow-wrap: anywhere; }
textarea { width: 100%; resize: vertical; font: inherit; color: inherit; background: transparent; }
button { justify-self: start; }
</style>
