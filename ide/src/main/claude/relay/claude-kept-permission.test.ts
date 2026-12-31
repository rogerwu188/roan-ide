import { expect, it, vi } from 'vitest'
import type { ClaudeSession } from '../structured/claude-structured-session-state'
import {
  applyLive,
  requiresAcquisition,
  runningMode,
  askKeptBypassLeavingPlan
} from './claude-kept-permission'

function fixture(pool: boolean) {
  const setPermissionMode = vi.fn(async () => {})
  const session = {
    connection: { localToolPermissions: pool, setPermissionMode },
    fence: 1,
    appliedInputOptions: new Map(),
    firstRootInit: { permissionMode: 'default' }
  } as unknown as ClaudeSession
  const sessions = new Map([['chat', session]])
  return { session, sessions, setPermissionMode, pick: applyLive(sessions, () => 500) }
}

it('changes local pool permissions inside a turn and keeps Plan until the user leaves', async () => {
  const { session, sessions, setPermissionMode, pick } = fixture(true)
  const target = { sessionId: 'chat', fence: 1 }
  expect(requiresAcquisition(sessions)('chat', 'full-access')).toBe(false)
  await pick({ ...target, mode: 'auto' })
  expect(setPermissionMode).toHaveBeenLastCalledWith('auto', { timeoutMs: 500 })
  expect(runningMode(sessions)('chat')).toBe('auto')
  await pick({ ...target, mode: 'ask' })
  expect(setPermissionMode).toHaveBeenLastCalledWith('default', { timeoutMs: 500 })
  session.appliedInputOptions.set('interactionMode', 'plan')
  await pick({ ...target, mode: 'full-access' })
  expect(setPermissionMode).toHaveBeenCalledTimes(2)
  await askKeptBypassLeavingPlan(session, 500)
  expect(setPermissionMode).toHaveBeenLastCalledWith('bypassPermissions', { timeoutMs: 500 })
  expect(session.bypassAccepted).toBe(true)
})

it('leaves direct Claude processes and stale picks alone', async () => {
  const direct = fixture(false)
  await direct.pick({ sessionId: 'chat', fence: 1, mode: 'full-access' })
  expect(direct.setPermissionMode).not.toHaveBeenCalled()
  const live = fixture(true)
  await live.pick({ sessionId: 'chat', fence: 0, mode: 'full-access' })
  expect(live.setPermissionMode).not.toHaveBeenCalled()
})
