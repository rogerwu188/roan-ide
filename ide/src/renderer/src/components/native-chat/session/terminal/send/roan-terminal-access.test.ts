import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { checkNativeChatExecution } from './native-chat-execution'

const member = {
  configured: true,
  baseUrl: 'https://sample.invalid',
  source: 'keychain' as const,
  keyPrefix: null,
  me: { name: 'Sam', role: 'member', live_v1: true }
}
const signedOut = { ...member, configured: false, me: null }
const getAuthStatus = vi.fn()

beforeEach(() => {
  vi.stubGlobal('window', { api: { roan: { getAuthStatus } } })
  applyRoanAuthStatus(member)
  roanUi.resetAccount()
})
afterEach(() => {
  expect(getRoanUiState()).toMatchObject({ panelOpen: false, poolEntry: null, loginOpen: false })
  applyRoanAuthStatus(null)
  getAuthStatus.mockReset()
  vi.unstubAllGlobals()
})

it('keeps the existing terminal for a live member', async () => {
  getAuthStatus.mockResolvedValue(member)
  await expect(checkNativeChatExecution()).resolves.toBe(true)
})
it.each([true, false])(
  'checks the login again before sending to a running TUI, accepted=%s',
  async (accepted) => {
    getAuthStatus.mockResolvedValue(signedOut)
    const send = checkNativeChatExecution()
    await vi.waitFor(() => expect(getRoanUiState().loginOpen).toBe(true))
    if (accepted) {
      applyRoanAuthStatus(member)
    }
    roanUi.closeLogin(accepted)
    await expect(send).resolves.toBe(accepted)
  }
)
it('refuses a stale member grant when live support disappears', async () => {
  getAuthStatus.mockResolvedValue({ ...member, me: { ...member.me, live_v1: false } })
  await expect(checkNativeChatExecution()).resolves.toBe(false)
})
