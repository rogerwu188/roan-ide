import type { ConnectCurrentRoanProfileResult } from '../../../shared/roan-profiles/roan-profiles'
import type { RoanCloudAuthConfig } from './profile-cloud-auth-config'
import { exchangeRoanCloudAuthCode } from './profile-cloud-client'
import { beginCloudConnectAttempt } from './profile-cloud-connect-attempts'
import type { RoanCloudAuthorizationCode } from './profile-cloud-pkce'
import { getCurrentRoanProfileAuthStatus } from './profile-cloud-service'
import {
  commitExchangedCloudSession,
  type CloudSessionCommitGuards
} from '../cloud-session/profile-cloud-session-commit'
import { ensureActiveRoanProfile } from '../profile-index-store'
import { loadOrCreateHostInstallationId } from '../../runtime/hosts/platform-probe/host-descriptor'

/** Redeems a code whose browser leg ran on another device; the verifier never left this host. */
export async function signInCurrentRoanProfileWithCode(
  userDataPath: string,
  config: RoanCloudAuthConfig,
  code: RoanCloudAuthorizationCode,
  guards: CloudSessionCommitGuards = {}
): Promise<ConnectCurrentRoanProfileResult> {
  const active = ensureActiveRoanProfile(userDataPath)
  const attempt = beginCloudConnectAttempt()
  const auth = () => getCurrentRoanProfileAuthStatus(userDataPath)
  let exchange: Awaited<ReturnType<typeof exchangeRoanCloudAuthCode>>
  try {
    exchange = await exchangeRoanCloudAuthCode(config, {
      ...code,
      localProfileId: active.profile.id,
      // Created if missing: a first sign-in may come before anything else wrote it.
      machineId: await loadOrCreateHostInstallationId(userDataPath).catch(() => null)
    })
  } catch (error) {
    return {
      status: 'failed',
      auth: auth(),
      error: error instanceof Error ? error.message : String(error)
    }
  }
  const outcome = await commitExchangedCloudSession({
    config,
    profileId: active.profile.id,
    userDataPath,
    attempt,
    exchange,
    guards
  })
  if (outcome.status === 'cancelled') {
    return { status: 'cancelled', auth: auth() }
  }
  if (outcome.status === 'refused') {
    // The refusal's English, and its code when it has one.
    return { ...outcome, status: 'failed', auth: auth() }
  }
  return {
    status: 'connected',
    auth: auth(),
    activeProfileId: outcome.list.activeProfileId,
    profiles: outcome.list.profiles
  }
}
