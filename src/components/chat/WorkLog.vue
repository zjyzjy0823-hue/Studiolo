<script setup lang="ts">
import { computed, ref, watch, type ObjectDirective } from 'vue'
import { describeToolCall, formatClockTime, formatElapsedTime, formatWorkLogDuration } from '../../services/chatHelpers'
import type { WorkLogProgress, WorkLogStep } from '../../services/messageSegments'
import type { SyncMode } from '../../services/sessionSync'
import OpusIcon from '../ui/OpusIcon.vue'
import ThoughtPulseIcon from './ThoughtPulseIcon.vue'
import ToolCallCard from './ToolCallCard.vue'

const props = defineProps<{
  processLabels?: Map<string, string>
  steps: WorkLogStep[]
  progress?: WorkLogProgress
  durationMs?: number
  activeStartedAt?: number
  preserveFold?: boolean
  epochSnapshot?: boolean
  syncMode?: SyncMode
  reveal?: { stepId: string }
  stepCount?: number
}>()

const emit = defineEmits<{
  openFile: [path: string]
  openSubagent: [sessionId: string]
}>()

const isOpen = ref(false)
const isEpoch = computed(() => props.syncMode === 'epoch' || props.epochSnapshot)
watch(() => !props.preserveFold && props.epochSnapshot && props.steps.some(step => step.type === 'tool'), showTools => {
  if (showTools) isOpen.value = true
}, { immediate: true })
watch(() => props.reveal, reveal => {
  if (reveal) isOpen.value = true
}, { immediate: true })

function onToggle(event: Event) {
  isOpen.value = (event.currentTarget as HTMLDetailsElement).open
}

function updateThoughtFade(element: HTMLElement) {
  element.classList.toggle('thought-fade', Math.ceil(element.scrollTop) + element.clientHeight < element.scrollHeight)
}

let thoughtResizeObserver: ResizeObserver | undefined
const vThoughtFade: ObjectDirective<HTMLParagraphElement> = {
  mounted(element) {
    thoughtResizeObserver ??= new ResizeObserver(entries => {
      for (const { target } of entries) updateThoughtFade(target as HTMLParagraphElement)
    })
    thoughtResizeObserver.observe(element)
  },
  updated: updateThoughtFade,
  unmounted(element) {
    thoughtResizeObserver?.unobserve(element)
  },
}

function onThoughtScroll(event: Event) {
  updateThoughtFade(event.currentTarget as HTMLParagraphElement)
}

const tools = computed(() => props.steps.flatMap(step => step.type === 'tool' ? [step.tool] : []))
const currentTool = computed(() => props.progress?.type === 'tool' ? describeToolCall(props.progress.tool) : undefined)
const isThinking = computed(() => props.progress?.type === 'thought')
const isWorking = computed(() => Boolean(props.progress) && (props.progress?.type !== 'tool' || props.progress.tool.status === 'running'))
const now = ref(Date.now())
watch(() => isWorking.value && props.activeStartedAt, (start, _, onCleanup) => {
  if (!start) return
  now.value = Date.now()
  const timer = setInterval(() => { now.value = Date.now() }, 1000)
  onCleanup(() => clearInterval(timer))
}, { immediate: true })
const liveElapsed = computed(() => isWorking.value && props.activeStartedAt
  ? formatElapsedTime(Math.max(0, now.value - props.activeStartedAt)) : '')
const label = computed(() => {
  if (currentTool.value) return currentTool.value.label
  if (isThinking.value) return '思考中'
  if (props.progress?.type === 'text') return '回复中'
  if (props.stepCount !== undefined && props.stepCount > 1) {
    const duration = formatWorkLogDuration(props.durationMs)
    return duration ? `工作步骤 · ${props.stepCount} 步 · ${duration}` : `工作步骤 · ${props.stepCount} 步`
  }
  if (isEpoch.value) return formatWorkLogDuration(props.durationMs) || '工作步骤'
  const elapsed = formatElapsedTime(props.durationMs)
  if (elapsed) return `用时 ${elapsed}`
  const durations = tools.value.flatMap(({ durationMs }) =>
    durationMs !== undefined && Number.isFinite(durationMs) && durationMs >= 0 ? [durationMs] : [],
  )
  if (!durations.length) return '用时未记录'
  return `工具用时 ${formatElapsedTime(durations.reduce((sum, ms) => sum + ms, 0))}`
})
</script>

<template>
  <details class="work-log" :open="isOpen" @toggle.self="onToggle">
    <summary class="work-log-toggle">
      <OpusIcon v-if="currentTool" :name="currentTool.icon" class="work-log-icon" />
      <ThoughtPulseIcon v-else-if="isThinking" class="work-log-icon" :active="!isOpen" />
      <span v-else-if="isWorking" class="work-log-spinner" aria-hidden="true" />
      <span class="work-log-label" :class="{ 'chat-progress-shimmer': isWorking }" aria-live="polite">{{ label }}</span>
      <span v-if="liveElapsed" class="num faint">{{ liveElapsed }}</span>
      <OpusIcon name="chevD" class="work-log-chevron" />
    </summary>

    <ol v-if="isOpen" class="work-log-timeline" aria-label="工作步骤">
      <li
        v-for="step in steps"
        :key="step.id"
        :data-work-step="step.id"
        :class="step.type === 'thought' ? 'step-thought' : `step-${step.tool.status ?? 'completed'}`"
      >
        <span class="step-marker" aria-hidden="true" />
        <details v-if="step.type === 'thought'" class="work-log-thought" :open="reveal?.stepId === step.id">
          <summary class="thought-label">
            <ThoughtPulseIcon :active="isThinking && step.id === steps.at(-1)?.id" />
            思考过程<OpusIcon name="chevD" class="thought-chevron" />
          </summary>
          <p v-thought-fade @scroll="onThoughtScroll">{{ step.text }}</p>
        </details>
        <ToolCallCard
          v-else
          :tool="step.tool"
          :process-label="step.tool.name === 'terminal' && step.tool.processId ? processLabels?.get(step.tool.processId) : undefined"
          :reveal="reveal?.stepId === step.id ? reveal : undefined"
          @open-file="path => emit('openFile', path)"
          @open-subagent="id => emit('openSubagent', id)"
        />
        <span v-if="step.type === 'tool'" class="step-time num" :title="step.tool.durationMs ? `用时 ${formatWorkLogDuration(step.tool.durationMs)}` : undefined">
          {{ step.tool.startedAt ? formatClockTime(step.tool.startedAt) : '—' }}
        </span>
      </li>
    </ol>
  </details>
</template>

<style scoped>
.work-log { min-width: 0; color: var(--text-2); font-size: calc(13px * var(--fs)); }
.work-log-toggle {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  max-width: 100%;
  min-height: 32px;
  padding-block: 4px;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
  list-style: none;
  cursor: pointer;
  user-select: none;
}
.work-log-toggle::-webkit-details-marker { display: none; }
.work-log-toggle:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.work-log-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.work-log-icon { width: 14px; height: 14px; flex: none; }
.work-log-chevron { width: 11px; height: 11px; flex: none; }
.work-log[open] > .work-log-toggle .work-log-chevron { transform: rotate(180deg); }
.work-log-toggle:hover .work-log-chevron { color: var(--text); }
.work-log-spinner {
  width: 12px;
  height: 12px;
  flex: none;
  border: 1.5px solid var(--accent);
  border-inline-end-color: transparent;
  border-radius: 50%;
}
.work-log-timeline {
  --work-step-height: 24px;
  display: grid;
  padding: 1px 2px 0 10px;
  margin: 0;
  list-style: none;
}
.work-log-timeline > li {
  position: relative;
  min-width: 0;
  padding-inline-start: 16px;
  display: flex;
  align-items: flex-start;
}
.work-log-timeline :deep(.tool-card) {
  min-width: 0;
  flex: 1;
}
.work-log-timeline > li:not(:last-child)::before {
  position: absolute;
  inset-block: calc(var(--work-step-height) / 2) calc(var(--work-step-height) / -2);
  inset-inline-start: 2px;
  width: 1px;
  background: var(--line-strong, var(--line));
  content: '';
}
.step-marker {
  position: absolute;
  inset-block-start: calc((var(--work-step-height) - 5px) / 2);
  inset-inline-start: 0;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--text-3);
  box-shadow: 0 0 0 2px var(--solid);
}
.step-thought .step-marker, .step-running .step-marker { background: var(--accent); }
.step-error .step-marker { background: var(--warn); }
.work-log-thought { min-width: 0; flex: 1; }
.thought-label {
  display: flex;
  width: fit-content;
  max-width: 100%;
  min-block-size: var(--work-step-height);
  align-items: center;
  gap: 7px;
  color: var(--text-2); font-weight: 540; list-style: none; cursor: pointer;
}
.thought-label::-webkit-details-marker { display: none; }
.thought-label .i { width: 13px; height: 13px; color: var(--accent); }
.thought-label .thought-chevron { width: 10px; height: 10px; color: var(--text-3); }
.work-log-thought[open] .thought-chevron { transform: rotate(180deg); }
.work-log-thought p {
  margin: 2px 0 6px;
  color: var(--text-2);
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 40vh;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.work-log-thought p.thought-fade {
  mask-image: linear-gradient(to bottom, #000 calc(100% - 18px), transparent);
}
.step-time {
  margin-left: auto;
  flex: none;
  white-space: nowrap;
  font-size: calc(10.5px * var(--fs));
  color: var(--text-3);
  opacity: .75;
  font-variant-numeric: tabular-nums;
  line-height: var(--work-step-height);
  padding-inline-start: 8px;
  display: inline-block;
}
@media (max-width: 380px) {
  .step-time {
    max-width: 5.5ch;
    overflow: hidden;
  }
}
@keyframes thought-reveal {
  from { max-height: 0; opacity: 0; }
  to { max-height: 40vh; opacity: 1; }
}
.work-log-thought[open] p { animation: thought-reveal 0.18s ease-out; }
@media (prefers-reduced-motion: reduce) {
  .work-log-thought[open] p { animation: none; }
}
@keyframes work-log-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: no-preference) {
  .work-log-spinner { animation: work-log-spin .85s linear infinite; }
}
@media (pointer: coarse) {
  .work-log-toggle { min-height: 36px; }
  .work-log-timeline { --work-step-height: 32px; }
  .thought-label { width: 100%; }
}
</style>
