import { expect, it } from 'vitest'
import { composerExecutionSource } from './composer-execution-source'
import type { RoanAuthStatus } from '../../../../../../shared/roan/types'

const status: RoanAuthStatus = {
  configured: true,
  source: 'keychain',
  keyPrefix: null,
  baseUrl: 'https://example.invalid',
  reviewOwner: 'account',
  me: { live_v1: true, role: 'user' }
}

it('labels local pool drafts without exposing a former account’s quota after sign out', () => {
  for (const agent of ['claude', 'codex']) {
    expect(composerExecutionSource(agent, true, null)).toEqual({ kind: 'pool' })
    expect(
      composerExecutionSource(agent, true, { ...status, configured: false, me: null })
    ).toEqual({ kind: 'pool' })
    expect(composerExecutionSource(agent, true, { ...status, errorCode: 'AUTH_FAILED' })).toEqual({
      kind: 'pool'
    })
    expect(composerExecutionSource(agent, true, status)).toEqual({ kind: 'pool', owner: 'account' })
    expect(
      composerExecutionSource(agent, true, {
        ...status,
        localExecutionEnabled: true,
        me: { role: 'admin' }
      })
    ).toEqual({ kind: 'local' })
    expect(composerExecutionSource(agent, false, null)).toBeNull()
  }
  expect(composerExecutionSource('other', true, null)).toBeNull()
})
