import assert from 'node:assert/strict'
import test from 'node:test'

import { readWorkspaceLayout, saveWorkspaceLayout, workspaceLayoutKey } from '../src/services/devWorkspaceLayout.ts'

const core = 'https://core.example.test'
const account = '7/2026-12-07T00:00:00Z'
const tenant = '12345678-abcd-1234-1234-1234567890ab'
const workspace = '9abcdef0-abcd-1234-1234-1234567890ab'
const key = workspaceLayoutKey(core, account, tenant, workspace)

function localFixture() {
  const rows = new Map()
  return { rows, getItem: k => rows.get(k), setItem: (k, v) => rows.set(k, v), removeItem: k => rows.delete(k) }
}

test('布局的键同时绑定 Core、已验证账号、个人空间和开发工作区，不保存原始标识', () => {
  assert.match(key, /^studiolo:dev-workspace-layout:v1:[a-f0-9]{64}$/)
  assert.equal(key, workspaceLayoutKey('https://CORE.example.test:443/', account, tenant.toUpperCase(), workspace.toUpperCase()))
  for (const other of [
    workspaceLayoutKey('https://other.example.test', account, tenant, workspace),
    workspaceLayoutKey(core, '9/2026-12-07T00:00:00Z', tenant, workspace),
    workspaceLayoutKey(core, account, workspace, workspace),
    workspaceLayoutKey(core, account, tenant, tenant),
  ]) assert.notEqual(key, other)
  for (const part of [core, account, tenant, workspace]) assert.equal(key.includes(part), false)
})

test('未认证、来源格式无效或非服务端工作区时不保存', () => {
  for (const origin of ['', 'file:///tmp/file.html', 'https://name:secret@core.example.test',
    'https://core.example.test/private', 'https://core.example.test?w=private', 'https://core.example.test/#private']) {
    assert.equal(workspaceLayoutKey(origin, account, tenant, workspace), null)
  }
  assert.equal(workspaceLayoutKey(core, null, tenant, workspace), null)
  assert.equal(workspaceLayoutKey(core, account, tenant, 'arbitrary-session'), null)
  const fixture = localFixture()
  assert.equal(saveWorkspaceLayout(fixture, null, 'split'), false)
  assert.equal(fixture.rows.size, 0)
})

test('只保存分栏偏好，恢复纵向删除记录，坏值/禁用存储不会阻断页面', () => {
  const fixture = localFixture()
  assert.deepEqual(readWorkspaceLayout(fixture, key), { mode: 'stacked', stored: true })
  assert.equal(saveWorkspaceLayout(fixture, key, 'split'), true)
  assert.deepEqual([...fixture.rows], [[key, 'split']])
  assert.deepEqual(readWorkspaceLayout(fixture, key), { mode: 'split', stored: true })
  fixture.rows.set(key, "{\"session\":\"not-a-layout\"}")
  assert.equal(readWorkspaceLayout(fixture, key).mode, 'stacked')
  assert.equal(saveWorkspaceLayout(fixture, key, 'stacked'), true)
  assert.equal(fixture.rows.size, 0)
  const blocked = () => { throw Error('blocked by browser policy') }
  const denied = { getItem: blocked, setItem: blocked, removeItem: blocked }
  assert.deepEqual(readWorkspaceLayout(denied, key), { mode: 'stacked', stored: false })
  assert.equal(saveWorkspaceLayout(denied, key, 'split'), false)
  assert.equal(saveWorkspaceLayout(denied, key, 'stacked'), false)
})
