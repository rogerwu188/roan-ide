// @vitest-environment happy-dom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from './roan-auth-state'
import {
  applyRoanProjectOptions,
  createRoanProject,
  getRoanProjectState,
  resetRoanProjects,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'
import { draftFor, type ChatDraft } from './project-chat'
import { usePoolEntry } from './use-pool-entry'

vi.mock('@/store/workspaces/selection/use-selected-worktree', () => ({
  useActiveWorktreeId: () => 'repo',
  useWorktreeById: (id: string | null) => (id ? { path: '/demo' } : null)
}))
vi.mock('@/store/use-app-store-keys', () => ({
  useAppStoreFieldsWhen: (enabled: boolean) => enabled
}))
vi.mock('@/lib/workspace/ownership/worktree-runtime-owner-state', () => ({
  workspaceOwnerKeys: []
}))
vi.mock('@/lib/workspace/ownership/recorded-workspace-owner', () => ({
  workspaceIsProvenLocal: () => true
}))

const original = Object.getOwnPropertyDescriptor(window, 'api')
afterEach(() => {
  cleanup()
  applyRoanAuthStatus(null)
  resetRoanProjects()
  window.localStorage.clear()
  if (original) {
    Object.defineProperty(window, 'api', original)
  } else {
    Reflect.deleteProperty(window, 'api')
  }
})

it.each(['admin', 'member'])(
  'restores a pool thread for %s, then stages a new unmatched checkout for selection',
  async (role) => {
    const repoInfo = vi.fn(async () => ({
      ok: true,
      remoteUrl: 'git@github.com:demo/maps.git',
      branch: 'fix/map'
    }))
    Object.defineProperty(window, 'api', {
      configurable: true,
      value: { roan: { repoInfo, updateSettings: async () => ({}) } }
    })
    applyRoanAuthStatus({
      configured: true,
      reviewOwner: 'demo',
      me: { role, name: 'demo' },
      baseUrl: 'https://dispatch.invalid',
      localExecutionEnabled: true,
      source: 'none',
      keyPrefix: null
    })
    applyRoanProjectOptions([{ name: 'maps', repos: ['demo/maps'] }, { name: 'other' }])
    selectRoanProject('maps')
    roanUi.projectsReady('maps')
    roanUi.selectTask('turn-2')
    roanUi.closePanel()
    roanUi.resetAccount(true, 'demo')
    roanUi.openPool({ startup: true })
    const drafts = new Map<string, ChatDraft>()
    renderHook(() => usePoolEntry(useRoanUi(), useRoanProjects(), 'demo', drafts))
    await waitFor(() => expect(getRoanUiState().poolEntry).toBeNull())
    expect(getRoanUiState()).toMatchObject({
      panelOpen: true,
      tab: 'tasks',
      selectedTaskId: null,
      workspace: { branch: 'fix/map' }
    })
    expect(getRoanProjectState().current).toBe('maps')
    const file = new File(['demo'], 'map.txt')
    repoInfo.mockResolvedValue({
      ok: true,
      remoteUrl: 'https://git.example.invalid/demo/maps',
      branch: 'other'
    })
    act(() => roanUi.openPool({ worktreeId: 'repo', prompt: 'continue', files: [file] }))
    await waitFor(() => expect(getRoanProjectState().current).toBe(''))
    expect(getRoanUiState().selectedTaskId).toBeNull()
    const snapshot = draftFor(
      drafts,
      { expectedOwner: 'demo', project: '' },
      null,
      'pool'
    ).snapshot()
    expect(snapshot.text).toBe('continue')
    expect(snapshot.items[0].file).toBe(file)
    act(() => roanUi.openPool({ worktreeId: null }))
    expect(repoInfo).toHaveBeenCalledTimes(2)
    expect(getRoanUiState().workspace).toBeNull()
  }
)

it('keeps the current project and switches only for a workspace entry', async () => {
  const updateSettings = vi.fn(async () => ({}))
  Object.defineProperty(window, 'api', {
    configurable: true,
    value: {
      roan: {
        repoInfo: async () => ({ ok: true, remoteUrl: 'git@github.com:demo/maps.git' }),
        getSettings: async () => ({}),
        createProject: async () => ({ ok: true, project: { name: 'fresh' } }),
        updateSettings
      }
    }
  })
  applyRoanAuthStatus({
    configured: true,
    reviewOwner: 'demo',
    me: { role: 'member', name: 'demo' },
    baseUrl: 'https://dispatch.invalid',
    localExecutionEnabled: true,
    source: 'none',
    keyPrefix: null
  })
  applyRoanProjectOptions([{ name: 'maps', repos: ['demo/maps'] }, { name: 'other' }])
  selectRoanProject('other')
  roanUi.resetAccount(true, 'demo')
  roanUi.openPool({ startup: true })
  const drafts = new Map<string, ChatDraft>()
  renderHook(() => usePoolEntry(useRoanUi(), useRoanProjects(), 'demo', drafts))
  const settled = () => waitFor(() => expect(getRoanUiState().poolEntry).toBeNull())
  // Restarting the app restores the last project instead of matching the open workspace.
  await settled()
  expect(getRoanProjectState().current).toBe('other')

  await act(async () => {
    await createRoanProject('fresh')
  })
  for (const open of [true, false]) {
    act(() => (open ? roanUi.openPanel('tasks') : roanUi.closePanel()))
    act(() => roanUi.openPool())
    await settled()
    expect(getRoanProjectState().current).toBe('fresh')
    expect(getRoanUiState().switchedProject).toBe('')
  }

  updateSettings.mockClear()
  act(() => roanUi.openPool({ worktreeId: 'repo' }))
  await settled()
  expect(getRoanProjectState()).toMatchObject({ current: 'maps', last: 'fresh' })
  expect(getRoanUiState().switchedProject).toBe('maps')
  expect(updateSettings).not.toHaveBeenCalled()

  act(() => selectRoanProject('other'))
  expect(getRoanUiState().switchedProject).toBe('')
})
