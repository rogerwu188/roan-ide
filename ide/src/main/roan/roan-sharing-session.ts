import { createHash } from 'node:crypto'
import { hasAppEnvironment, getAppEnvironment } from '../../shared/app-lifecycle/app-environment'
import { schedulerOrigin } from '../../shared/roan/scheduler-url'
import { ensureActiveRoanProfile } from '../roan-profiles/profile-index-store'
import { executionGeneration } from './roan-execution-session'
import { getMeWithKey, roanBaseUrl } from './roan-http'
import { reviewOwner } from './roan-review-comments'
import { readAccountSettings } from './roan-settings'
import { loadRoanKey } from './roan-keychain'

type SharingSession = {
  token: string
  apiUrl: string
  profileId: string
  owner: string
  replayOwner: string
  assertCurrent: () => void
}

export function sharingOrigin(): string {
  const site = schedulerOrigin(roanBaseUrl())
  if (
    !site ||
    (site.startsWith('http:') && hasAppEnvironment() && getAppEnvironment().isPackaged())
  ) {
    throw new Error('Invalid ROAN OS origin')
  }
  return site
}

export async function withSharingSession<T>(
  userDataPath: string,
  operation: (session: SharingSession) => Promise<T>
): Promise<{ status: 'ok'; value: T } | { status: 'reconnect-required' }> {
  const apiUrl = sharingOrigin()
  const generation = executionGeneration()
  const { activeOwner } = readAccountSettings()
  const profileId = ensureActiveRoanProfile(userDataPath).profile.id
  const assertCurrent = (): void => {
    if (
      generation !== executionGeneration() ||
      activeOwner !== readAccountSettings().activeOwner ||
      apiUrl !== sharingOrigin() ||
      profileId !== ensureActiveRoanProfile(userDataPath).profile.id
    ) {
      throw new Error('ROAN OS account changed')
    }
  }
  const { key, email } = await loadRoanKey(apiUrl)
  assertCurrent()
  if (!key) {
    return { status: 'reconnect-required' }
  }
  const me = await getMeWithKey(key, apiUrl)
  assertCurrent()
  if (me.status === 401) {
    return { status: 'reconnect-required' }
  }
  if (!me.ok || !me.data?.name) {
    throw new Error('ROAN OS identity unavailable')
  }
  // A rejoined member can have the same email. Never replay a pending upload under a new key.
  const member = me.data.email || email
  const replayOwner = createHash('sha256')
    .update(JSON.stringify([apiUrl, member ?? me.data.name, key]))
    .digest('hex')
  // Saved edit tokens survive key rotation. The server still requires ownership of the slug.
  const owner = reviewOwner(apiUrl, member) ?? replayOwner
  if (activeOwner && activeOwner !== owner) {
    return { status: 'reconnect-required' }
  }
  try {
    const value = await operation({
      token: key,
      apiUrl,
      profileId,
      owner,
      replayOwner,
      assertCurrent
    })
    assertCurrent()
    return { status: 'ok', value }
  } catch (error) {
    assertCurrent()
    if (error instanceof Error && 'statusCode' in error && error.statusCode === 401) {
      return { status: 'reconnect-required' }
    }
    throw error
  }
}
