import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex } from '@noble/hashes/utils.js'

export type WorkspaceLayout = 'stacked' | 'split'
type LayoutStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>

const keyPrefix = 'studiolo:dev-workspace-layout:v1:'
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i

/** These are verified account/registry identifiers, not credentials. Only a digest is retained. */
export function workspaceLayoutKey(coreOrigin: string, account: string | null, tenantId: string, workspaceId: string) {
  if (!account || !uuid.test(tenantId) || !uuid.test(workspaceId)) return null
  try {
    const url = new URL(coreOrigin)
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password
      || url.pathname !== '/' || url.search || url.hash) return null
    const scope = JSON.stringify([url.origin, account, tenantId.toLowerCase(), workspaceId.toLowerCase()])
    return keyPrefix + bytesToHex(sha256(new TextEncoder().encode(scope)))
  } catch {
    return null
  }
}

export function readWorkspaceLayout(storage: LayoutStorage | undefined, key: string | null, fallback: WorkspaceLayout = 'stacked') {
  if (!storage || !key) return { mode: fallback, stored: false }
  try {
    const stored = storage.getItem(key)
    const mode = stored === 'stacked' || stored === 'split' ? stored : fallback
    return { mode, stored: true }
  } catch {
    return { mode: fallback, stored: false }
  }
}

export function saveWorkspaceLayout(storage: LayoutStorage | undefined, key: string | null, mode: WorkspaceLayout, fallback: WorkspaceLayout = 'stacked'): boolean {
  if (!storage || !key) return false
  try {
    if (mode !== fallback) storage.setItem(key, mode)
    else storage.removeItem(key)
    return true
  } catch {
    return false
  }
}
