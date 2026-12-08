<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import OpusIcon from '../ui/OpusIcon.vue'
import type { AgentNode } from '../../types/fleet'
import type { DevProject, DevWorkspace } from '../../services/devWorkspaces'
import type { FleetRepo } from '../../services/devWorkspacePresentation'
import type { StagedInboxTicket } from '../../services/devHandoff'

const props = defineProps<{
  projects: DevProject[]
  workspacesByProject: Record<string, DevWorkspace[]>
  workspaceMoreByProject: Record<string, string | null>
  workspaceLoadingByProject: Record<string, boolean>
  repos: FleetRepo[]
  nodes: AgentNode[]
  showArchived: boolean
  projectLoading: boolean
  projectMore: string | null
  projectError: string
  linkError: string
  stagedTicket: StagedInboxTicket | null
}>()

const emit = defineEmits<{
  'update:showArchived': [value: boolean]
  refresh: []
  createProject: []
  createWorkspace: [projectId: string]
  openWorkspace: [projectId: string, workspaceId: string]
  renewWorkspace: [projectId: string, workspace: DevWorkspace]
  archiveWorkspace: [projectId: string, workspace: DevWorkspace]
  loadMoreProjects: []
  loadMoreWorkspaces: [projectId: string]
  dismissStagedTicket: []
}>()

const search = ref('')
const openMenuId = ref<string | null>(null)
const spinning = ref(false)
let spinTimer: ReturnType<typeof setTimeout> | undefined

function nodeInfo(nodeId: string) {
  const n = props.nodes.find(item => item.id === nodeId)
  return {
    name: n?.name ?? '节点不可见',
    online: n?.status === 'online',
  }
}

function repoRecognized(repoKey: string) {
  return props.repos.some(item => item.key === repoKey)
}

function shortSha(sha: string | null) {
  return sha ? sha.slice(0, 7) : '未固定'
}

const filteredGroups = computed(() => {
  const q = search.value.trim().toLowerCase()
  return props.projects
    .map(project => {
      const list = props.workspacesByProject[project.id] ?? []
      const visible = list.filter(ws => props.showArchived || ws.status === 'active')
      if (!q) return { project, workspaces: visible }
      const projHit = project.name.toLowerCase().includes(q)
      const matched = projHit
        ? visible
        : visible.filter(ws => ws.name.toLowerCase().includes(q) || (ws.desiredBaseSha ?? '').toLowerCase().includes(q))
      if (!projHit && !matched.length) return null
      return { project, workspaces: matched }
    })
    .filter((g): g is { project: DevProject; workspaces: DevWorkspace[] } => g !== null)
})

function triggerRefresh() {
  spinning.value = true
  if (spinTimer) clearTimeout(spinTimer)
  spinTimer = setTimeout(() => { spinning.value = false }, 500)
  emit('refresh')
}

function closeMenuOutside(e: MouseEvent) {
  if (!openMenuId.value) return
  if (!(e.target as Element | null)?.closest('.ws-card-more')) openMenuId.value = null
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && openMenuId.value) openMenuId.value = null
}

onMounted(() => {
  document.addEventListener('click', closeMenuOutside)
  document.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  if (spinTimer) clearTimeout(spinTimer)
  document.removeEventListener('click', closeMenuOutside)
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div class="hall">
    <!-- 顶部极简工具条 -->
    <header class="hall-bar">
      <div class="hall-search">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" />
        </svg>
        <input v-model="search" type="search" aria-label="筛选项目或工作区" autocomplete="off" />
      </div>

      <div class="hall-bar-right">
        <button
          type="button"
          class="wicon-btn"
          :aria-pressed="showArchived"
          aria-label="显示已归档工作区"
          :data-tip="showArchived ? '隐藏已归档' : '显示已归档'"
          @click="emit('update:showArchived', !showArchived)"
        >
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
            <rect x="3.5" y="4.5" width="17" height="4" rx="1" />
            <path d="M5 8.5v10a1.5 1.5 0 0 0 1.5 1.5h11a1.5 1.5 0 0 0 1.5-1.5v-10M10 13h4" />
          </svg>
        </button>

        <button
          type="button"
          class="wicon-btn"
          :class="{ 'is-spinning': spinning }"
          :disabled="projectLoading"
          aria-label="刷新项目与工作区"
          data-tip="刷新"
          @click="triggerRefresh"
        >
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M20.5 12a8.5 8.5 0 1 1-2.5-6" /><path d="M20.5 4v5h-5" />
          </svg>
        </button>

        <button
          type="button"
          class="wbtn wbtn-primary"
          :disabled="!!projectError && !projects.length"
          @click="emit('createProject')"
        >
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
          <span>登记项目</span>
        </button>
      </div>
    </header>

    <div class="hall-scroll">
      <div class="hall-inner">
        <!-- 从开发工单带入的待预填提示条（仅暂存，未派工） -->
        <div v-if="stagedTicket" class="staged-banner" role="status">
          <span class="staged-dot" aria-hidden="true" />
          <div class="staged-copy">
            <strong>已带入工单草稿：{{ stagedTicket.title }}</strong>
            <span>进入任意工作区后将自动作为起点草稿预填，不会自动启动 Agent</span>
          </div>
          <button type="button" class="wicon-btn" aria-label="清除暂存工单" @click="emit('dismissStagedTicket')">
            <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 6.5 17.5 17.5M17.5 6.5 6.5 17.5" /></svg>
          </button>
        </div>

        <p v-if="linkError" class="hall-alert" role="alert">{{ linkError }}</p>
        <p v-if="projectError" class="hall-alert" role="alert">{{ projectError }}</p>

        <div v-if="projectLoading && !projects.length" class="hall-empty" role="status">正在加载项目…</div>
        <div v-else-if="!projects.length" class="hall-empty">
          <p>暂无已登记项目</p>
          <button type="button" class="wbtn wbtn-primary" @click="emit('createProject')">登记第一个项目</button>
        </div>
        <div v-else-if="!filteredGroups.length" class="hall-empty">没有匹配的项目或工作区</div>

        <template v-else>
          <section v-for="{ project, workspaces } in filteredGroups" :key="project.id" class="proj-group">
            <div class="proj-group-head">
              <svg class="ic proj-ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H19v16.5H6.5A2.5 2.5 0 0 0 4 22V5.5z" />
                <path d="M4 18.5A2.5 2.5 0 0 1 6.5 16H19" />
              </svg>
              <h2>{{ project.name }}</h2>
              <span class="wtag" :class="repoRecognized(project.repoKey) ? 'ok' : ''">
                {{ repoRecognized(project.repoKey) ? 'Fleet 已识别' : '未见近期回报' }}
              </span>
              <span class="spacer" />
              <button
                type="button"
                class="wicon-btn"
                aria-label="在此项目下新建工作区"
                data-tip="新建工作区"
                @click="emit('createWorkspace', project.id)"
              >
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
              </button>
            </div>

            <div v-if="workspaceLoadingByProject[project.id] && !workspaces.length" class="group-empty" role="status">
              正在加载工作区…
            </div>
            <div v-else-if="!workspaces.length" class="group-empty">
              <span>暂无工作区</span>
              <button type="button" class="wbtn wbtn-ghost wbtn-xs" @click="emit('createWorkspace', project.id)">
                新建工作区
              </button>
            </div>

            <div v-else class="ws-cards">
              <article
                v-for="ws in workspaces"
                :key="ws.id"
                class="ws-card"
                :class="{ archived: ws.status === 'archived', 'menu-open': openMenuId === ws.id }"
              >
                <button
                  type="button"
                  class="ws-card-hit"
                  :aria-label="`进入工作区 ${ws.name}`"
                  @click="emit('openWorkspace', project.id, ws.id)"
                />

                <div class="ws-card-top">
                  <div class="ws-card-title">
                    <b>{{ ws.name }}</b>
                    <span class="wtag mono num">G{{ ws.generation }}</span>
                    <span v-if="ws.status === 'archived'" class="wtag">已归档</span>
                  </div>
                  <div class="ws-card-more">
                    <button
                      type="button"
                      class="wicon-btn card-dots"
                      aria-label="工作区操作"
                      :aria-expanded="openMenuId === ws.id"
                      @click.stop="openMenuId = openMenuId === ws.id ? null : ws.id"
                    >
                      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                        <circle cx="12" cy="5.5" r="1.55" fill="currentColor" stroke="none" />
                        <circle cx="12" cy="12" r="1.55" fill="currentColor" stroke="none" />
                        <circle cx="12" cy="18.5" r="1.55" fill="currentColor" stroke="none" />
                      </svg>
                    </button>
                    <div v-if="openMenuId === ws.id" class="card-menu" role="menu">
                      <button
                        type="button"
                        role="menuitem"
                        @click.stop="openMenuId = null; emit('renewWorkspace', project.id, ws)"
                      >
                        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                          <path d="M20.5 12a8.5 8.5 0 1 1-2.5-6" /><path d="M20.5 4v5h-5" />
                        </svg>
                        <span>{{ ws.status === 'archived' ? '重新启用' : '开启新一代' }}</span>
                      </button>
                      <button
                        v-if="ws.status === 'active'"
                        type="button"
                        role="menuitem"
                        class="danger"
                        @click.stop="openMenuId = null; emit('archiveWorkspace', project.id, ws)"
                      >
                        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                          <rect x="3.5" y="4.5" width="17" height="4" rx="1" />
                          <path d="M5 8.5v10a1.5 1.5 0 0 0 1.5 1.5h11a1.5 1.5 0 0 0 1.5-1.5v-10M10 13h4" />
                        </svg>
                        <span>归档</span>
                      </button>
                    </div>
                  </div>
                </div>

                <!-- 迷你拓扑缩略图 + Agent 头像 -->
                <div class="ws-card-viz">
                  <svg class="mini-dag" viewBox="0 0 156 38" fill="none" aria-hidden="true">
                    <path
                      d="M36 19 C56 19, 58 10, 78 10 M36 19 C56 19, 58 28, 78 28 M100 10 C114 10, 114 19, 130 19 M100 28 C114 28, 114 19, 130 19"
                      stroke="currentColor"
                      stroke-opacity="0.22"
                      stroke-width="1.35"
                    />
                    <rect x="6" y="12" width="30" height="14" rx="3" fill="var(--solid)" stroke="currentColor" stroke-opacity="0.25" />
                    <rect x="6" y="12" width="7" height="14" rx="2" fill="var(--accent)" fill-opacity="0.82" />
                    <circle cx="89" cy="10" r="6" fill="var(--solid)" stroke="var(--accent)" stroke-width="1.5" />
                    <circle cx="89" cy="28" r="6" fill="var(--solid)" stroke="currentColor" stroke-opacity="0.28" stroke-dasharray="2.5 2" />
                    <rect x="130" y="12" width="14" height="14" rx="3.5" fill="var(--solid)" stroke="currentColor" stroke-opacity="0.24" />
                  </svg>

                  <div class="ws-card-avatars" aria-hidden="true">
                    <span class="mini-av mini-av--opencode" title="OpenCode">
                      <OpusIcon name="opencode" />
                    </span>
                    <span class="mini-av mini-av--hermes" title="Hermes">
                      <img src="/hermes-agent.png" alt="" />
                    </span>
                  </div>
                </div>

                <div class="ws-card-foot">
                  <span class="node-pill" :class="{ online: nodeInfo(ws.desiredNodeId).online }">
                    {{ nodeInfo(ws.desiredNodeId).name }}
                  </span>
                  <span class="mono">{{ shortSha(ws.desiredBaseSha) }}</span>
                </div>
              </article>
            </div>

            <div v-if="workspaceMoreByProject[project.id]" class="group-more">
              <button
                type="button"
                class="wbtn wbtn-ghost wbtn-xs"
                :disabled="workspaceLoadingByProject[project.id]"
                @click="emit('loadMoreWorkspaces', project.id)"
              >
                加载更多工作区
              </button>
            </div>
          </section>

          <div v-if="projectMore" class="hall-more">
            <button type="button" class="wbtn wbtn-ghost" :disabled="projectLoading" @click="emit('loadMoreProjects')">
              加载更多项目
            </button>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.hall {
  height: 100%;
  min-height: 0;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  background: var(--surface-2);
  backdrop-filter: var(--material-filter);
}
.ic {
  width: 15px;
  height: 15px;
  flex: none;
  stroke: currentColor;
  fill: none;
  stroke-width: 1.75;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.mono { font-family: var(--font-mono); font-size: .88em; }
.num { font-variant-numeric: tabular-nums; }
@keyframes spinOnce { from { rotate: 0deg; } to { rotate: 360deg; } }
@keyframes fadeUp { from { opacity: 0; translate: 0 6px; } to { opacity: 1; translate: 0 0; } }
@keyframes menuIn { from { opacity: 0; transform: translateY(-4px) scale(.96); } to { opacity: 1; transform: translateY(0) scale(1); } }
.is-spinning .ic { animation: spinOnce 480ms var(--ease-out); }

.hall-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  height: 48px;
  padding: 0 24px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
  position: relative;
  z-index: 10;
}
.hall-bar-right { display: flex; align-items: center; gap: 6px; }
.hall-search { position: relative; width: 240px; display: flex; align-items: center; }
.hall-search .ic { position: absolute; left: 9px; width: 14px; height: 14px; color: var(--text-3); pointer-events: none; }
.hall-search input {
  width: 100%;
  height: 30px;
  padding: 0 10px 0 30px;
  border-radius: var(--r-sm);
  background: var(--solid);
  border: 1px solid var(--line-strong);
  font-size: calc(12.5px * var(--fs));
  color: var(--text);
  outline: none;
}
.hall-search input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }

.wbtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 30px;
  padding: 0 11px;
  border-radius: var(--r-sm);
  font-size: calc(12.5px * var(--fs));
  font-weight: 560;
  white-space: nowrap;
  cursor: pointer;
}
.wbtn:disabled { opacity: .45; cursor: not-allowed; }
.wbtn-xs { height: 26px; padding: 0 9px; font-size: calc(12px * var(--fs)); }
.wbtn-primary { background: var(--accent); color: var(--accent-ink); }
.wbtn-primary:hover:not(:disabled) { background: var(--accent-hover); }
.wbtn-ghost { background: var(--solid); color: var(--text); box-shadow: inset 0 0 0 1px var(--line-strong); }
.wbtn-ghost:hover:not(:disabled) { background: var(--surface-3); }

.wicon-btn {
  position: relative;
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  display: inline-grid;
  place-items: center;
  color: var(--text-2);
  cursor: pointer;
}
.wicon-btn:hover { background: var(--surface-3); color: var(--text); }
.wicon-btn[aria-pressed="true"] { background: var(--solid); color: var(--accent); box-shadow: var(--shadow-1); }
.wicon-btn[data-tip]::after {
  content: attr(data-tip);
  position: absolute;
  left: 50%;
  top: calc(100% + 7px);
  transform: translateX(-50%) translateY(-3px);
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--text);
  color: var(--inv);
  font-size: 11px;
  font-weight: 550;
  white-space: nowrap;
  pointer-events: none;
  opacity: 0;
  z-index: 60;
  box-shadow: var(--shadow-2);
  transition: opacity 150ms var(--ease-out), transform 180ms var(--ease-spring);
}
.wicon-btn[data-tip]:hover::after,
.wicon-btn[data-tip]:focus-visible::after {
  opacity: 1;
  transform: translateX(-50%) translateY(0);
}

.wtag {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: var(--r-pill);
  font-size: calc(11px * var(--fs));
  font-weight: 580;
  white-space: nowrap;
  background: var(--surface-3);
  color: var(--text-2);
}
.wtag.ok { background: var(--ok-soft); color: var(--ok); }

.hall-scroll { overflow: auto; min-height: 0; padding: 24px 28px 40px; }
.hall-inner { max-width: 1140px; margin: 0 auto; display: grid; gap: 26px; animation: fadeUp 220ms var(--ease-out) both; }

.staged-banner {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-radius: var(--r-md);
  background: var(--accent-soft);
  border: 1px solid var(--accent-line);
}
.staged-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); flex: none; }
.staged-copy { flex: 1; min-width: 0; display: grid; gap: 1px; }
.staged-copy strong { font-size: calc(13px * var(--fs)); color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.staged-copy span { font-size: calc(11.5px * var(--fs)); color: var(--text-2); }

.hall-alert {
  margin: 0;
  padding: 10px 14px;
  border-radius: var(--r-sm);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: calc(12.5px * var(--fs));
}
.hall-empty {
  padding: 64px 20px;
  display: grid;
  place-items: center;
  gap: 12px;
  color: var(--text-3);
  font-size: calc(13px * var(--fs));
}
.hall-empty p { margin: 0; }

.proj-group { display: grid; gap: 12px; }
.proj-group-head {
  display: flex;
  align-items: center;
  gap: 9px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--line);
}
.proj-ic { color: var(--text-2); }
.proj-group-head h2 { margin: 0; font-size: calc(15px * var(--fs)); font-weight: 660; letter-spacing: -.01em; }
.proj-group-head .spacer { flex: 1; }

.group-empty {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 16px;
  border-radius: var(--r-md);
  border: 1px dashed var(--line-strong);
  color: var(--text-3);
  font-size: calc(12.5px * var(--fs));
}

.ws-cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 14px;
}
.ws-card {
  position: relative;
  height: 156px;
  border-radius: var(--r-lg);
  background: var(--solid);
  box-shadow: var(--shadow-1);
  display: grid;
  grid-template-rows: auto 1fr auto;
  padding: 14px 16px;
  transition: transform 200ms var(--ease-spring), box-shadow 200ms var(--ease-out);
}
.ws-card:hover { transform: translateY(-2px); box-shadow: 0 10px 26px -10px rgba(15, 23, 42, .18), 0 0 0 1px var(--accent-line); }
.ws-card.archived { opacity: .66; }
.ws-card.menu-open { z-index: 30; }

.ws-card-hit { position: absolute; inset: 0; border-radius: inherit; z-index: 1; cursor: pointer; }
.ws-card-top, .ws-card-viz, .ws-card-foot { position: relative; z-index: 2; pointer-events: none; }
.ws-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ws-card-title { display: flex; align-items: center; gap: 7px; min-width: 0; }
.ws-card-title b { font-size: calc(14.5px * var(--fs)); font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ws-card-more { pointer-events: auto; position: relative; }
.card-dots { opacity: .6; }
.ws-card:hover .card-dots, .ws-card.menu-open .card-dots { opacity: 1; }

.card-menu {
  position: absolute;
  right: 0;
  top: calc(100% + 4px);
  width: 148px;
  padding: 5px;
  border-radius: var(--r-md);
  background: var(--solid);
  box-shadow: var(--shadow-2);
  z-index: 45;
  display: grid;
  gap: 2px;
  transform-origin: top right;
  animation: menuIn 160ms var(--ease-spring) both;
}
.card-menu button {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  height: 30px;
  padding: 0 9px;
  border-radius: 6px;
  font-size: calc(12.5px * var(--fs));
  font-weight: 540;
  color: var(--text);
  text-align: left;
  cursor: pointer;
}
.card-menu button:hover { background: var(--surface-2); }
.card-menu button.danger { color: var(--danger); }
.card-menu button.danger:hover { background: var(--danger-soft); }

.ws-card-viz { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 6px 0; color: var(--text-2); }
.mini-dag { width: 156px; height: 38px; flex: none; }
.ws-card-avatars { display: flex; align-items: center; }
.mini-av {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  border: 2px solid var(--solid);
  margin-left: -6px;
  overflow: hidden;
  background: var(--surface-3);
  color: var(--text);
}
.mini-av:first-child { margin-left: 0; }
.mini-av--opencode { background: #141416; color: #f2f2f5; }
.mini-av--opencode :deep(.i) { width: 13px; height: 13px; }
.mini-av--hermes img { width: 100%; height: 100%; object-fit: cover; display: block; }

.ws-card-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: calc(11.5px * var(--fs));
  color: var(--text-3);
  padding-top: 8px;
  border-top: 1px solid var(--line);
}
.node-pill { display: inline-flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.node-pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--text-3); flex: none; }
.node-pill.online::before { background: var(--ok); box-shadow: 0 0 0 3px var(--ok-soft); }

.group-more, .hall-more { display: flex; justify-content: flex-start; }
</style>
