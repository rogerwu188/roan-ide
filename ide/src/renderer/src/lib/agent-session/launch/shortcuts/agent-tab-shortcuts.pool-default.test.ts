// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { useAppStore } from '@/store/index'
import type { TuiAgent } from '../../../../../../shared/agent-launch/catalog/tui-agent'
import { resolveDefaultAgentForWorkspace } from './agent-tab-shortcuts'

const member = {
  configured: true,
  source: 'keychain' as const,
  keyPrefix: null,
  baseUrl: 'https://team.invalid',
  me: { role: 'member', name: 'Lin', live_v1: true }
}

function pick(
  hostId: 'local' | 'ssh:box',
  detectedAgentIds: TuiAgent[] | null,
  disabledTuiAgents: TuiAgent[] = [],
  defaultTuiAgent: TuiAgent | null = null
) {
  // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: the resolver reads only the repo and worktree fields given here.
  const store = {
    ...useAppStore.getState(),
    repos: [{ id: 'project', path: '/project', executionHostId: hostId }],
    worktreesByRepo: { project: [{ id: 'tree', repoId: 'project', path: '/project', hostId }] }
  } as unknown as ReturnType<typeof useAppStore.getState>
  return resolveDefaultAgentForWorkspace({
    defaultTuiAgent,
    detectedAgentIds,
    disabledTuiAgents,
    // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: only the worktree and repo ids select the host.
    chatIn: { store, workspace: { worktreeId: 'tree', repoId: 'project' } as never }
  })
}

beforeEach(() => {
  vi.stubGlobal('window', Object.assign(window, { api: { roan: {} } }))
  applyRoanAuthStatus(member)
})
afterEach(() => {
  applyRoanAuthStatus(null)
  vi.unstubAllGlobals()
})

it('keeps the original Claude, Codex, then others order when detection omits pool agents', () => {
  expect(pick('local', ['gemini'])).toBe('claude')
  expect(pick('local', [])).toBe('claude')
  expect(pick('local', ['gemini'], ['claude'])).toBe('codex')
  expect(pick('local', ['gemini'], ['claude', 'codex'])).toBe('gemini')
})

it('keeps an explicit choice, a pending detection and remote hosts unchanged', () => {
  expect(pick('local', ['gemini'], [], 'gemini')).toBe('gemini')
  expect(pick('local', null)).toBeNull()
  expect(pick('ssh:box', ['gemini'])).toBe('gemini')
})
