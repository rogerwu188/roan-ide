import { describe, expect, it } from 'vitest'
import type { RoanProfileCloudSummary } from '../../../../shared/roan-profiles/roan-profiles'
import { appRailAccount } from './AppRailAccountMenu'

const CLOUD: RoanProfileCloudSummary = {
  cloudProfileId: 'c1',
  userId: 'u1',
  email: 'alex@example.com',
  displayName: 'Alex Chen',
  linkedAt: 1
}

describe('appRailAccount', () => {
  it('prefers the display name, then the email, then the fallback', () => {
    expect(appRailAccount(CLOUD, 'ROAN IDE account')).toEqual({
      name: 'Alex Chen',
      email: 'alex@example.com',
      initial: 'A'
    })
    expect(appRailAccount({ ...CLOUD, displayName: '  ' }, 'ROAN IDE account').name).toBe(
      'alex@example.com'
    )
    expect(appRailAccount(undefined, 'ROAN IDE account')).toEqual({
      name: 'ROAN IDE account',
      email: undefined,
      initial: 'O'
    })
  })
})
