import { mocks } from './launch-work-item-direct-test-fixture'
import { afterEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { launchWorkItemDirect } from './launch-work-item-direct'

afterEach(() => {
  roanUi.closeLogin()
  applyRoanAuthStatus(null)
  vi.unstubAllGlobals()
})

it.each([
  ['github', 'issue'],
  ['github', 'pr'],
  ['gitlab', 'issue'],
  ['gitlab', 'mr'],
  ['linear', 'issue'],
  ['jira', 'issue']
] as const)(
  'waits for sign-in before creating the original %s %s workspace',
  async (provider, type) => {
    Object.assign(window.api, { roan: {} })
    applyRoanAuthStatus(null)
    const opened = launchWorkItemDirect({
      item: {
        provider,
        type,
        title: 'Example',
        url: 'https://example.invalid/items/7',
        number: 7,
        pasteContent: 'Review the example'
      },
      launchSource: 'task_page',
      repoId: 'repo-1',
      openModalFallback: mocks.openModalFallback
    })
    expect(getRoanUiState().loginOpen).toBe(true)
    expect(mocks.createWorktree).not.toHaveBeenCalled()
    applyRoanAuthStatus({
      configured: true,
      source: 'keychain',
      keyPrefix: null,
      baseUrl: 'https://team.invalid',
      me: { name: 'Sam', role: 'member', live_v1: true }
    })
    roanUi.closeLogin(true)
    await expect(opened).resolves.toBe(true)
    expect(mocks.createWorktree).toHaveBeenCalledTimes(1)
    expect(mocks.activateAndRevealWorktree).toHaveBeenCalledTimes(1)
    expect(getRoanUiState()).toMatchObject({ panelOpen: false, poolEntry: null })
  }
)
