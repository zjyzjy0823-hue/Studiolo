import { readonly, ref } from 'vue'

const STORAGE_KEY = 'studiolo.fleet.autoSummarizeBackground'

function readStoredEnabled(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEY) === 'true'
  } catch {
    return false
  }
}

const enabled = ref(readStoredEnabled())
const enabledPreference = readonly(enabled)

function setEnabled(value: boolean) {
  enabled.value = value
  try {
    localStorage.setItem(STORAGE_KEY, String(value))
  } catch {
    // 存储受限时保留当前运行中的设置。
  }
}

export function useAutoSummarize() {
  return { enabled: enabledPreference, setEnabled }
}
