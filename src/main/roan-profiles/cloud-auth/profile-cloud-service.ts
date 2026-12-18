import type {
  ConnectCurrentRoanProfileResult,
  CreateCloudLinkedRoanProfileArgs,
  CreateCloudLinkedRoanProfileResult,
  RoanProfileAuthStatus,
  SelectRoanProfileOrgResult,
  SignOutCurrentRoanProfileResult
} from '../../../shared/roan-profiles/roan-profiles'
import { ensureActiveRoanProfile } from '../profile-index-store'
import { getRoanCloudAuthConfig, isRoanCloudDevAuthEnabled } from './profile-cloud-auth-config'
import {
  invalidateCloudSessionChanges,
  readCloudSession,
  signInCloudSession,
  signOutCloudSession
} from '../cloud-session/profile-cloud-session-owner'
import {
  createRoanCloudProfile,
  exchangeRoanCloudAuthCode,
  revokeRoanCloudSession
} from './profile-cloud-client'
import { beginRoanCloudPkceFlow, type RoanCloudBrowserReturn } from './profile-cloud-pkce'
import { roanCloudCallbackOutcomeOf } from './profile-cloud-callback-page'
import {
  createCloudLinkedRoanProfileRecord,
  unlinkRoanProfileFromCloud
} from './profile-cloud-index'
import { runWithFreshRoanCloudSession } from '../cloud-session/profile-cloud-session-refresh'
import {
  connectDevRoanCloudProfile,
  createDevCloudLinkedRoanProfile,
  selectDevRoanCloudOrg
} from './profile-cloud-dev-service'
import { getRoanProfileAuthStatusFromProfile } from './profile-cloud-auth-status'
import { selectCloudOrg } from '../cloud-org/profile-cloud-org-selection'
import {
  endRoanCloudSignInProgress,
  setRoanCloudSignInLink,
  startRoanCloudSignInProgress
} from './profile-cloud-sign-in-progress'
import { clearRelayRegionPreferenceCache } from '../../runtime/mobile-cloud-relay/region-selection/relay-region-preference'

import './profile-cloud-capability-refresh'
import {
  commitExchangedCloudSession,
  type CloudSessionCommitGuards
} from '../cloud-session/profile-cloud-session-commit'
import * as connectAttempts from './profile-cloud-connect-attempts'
import { loadOrCreateHostInstallationId } from '../../runtime/hosts/platform-probe/host-descriptor'

function invalidateOutstandingCloudConnectAttempts(): number {
  const epoch = connectAttempts.supersedeCloudConnectAttempts()
  endRoanCloudSignInProgress()
  return epoch
}

export function getCurrentRoanProfileAuthStatus(userDataPath: string): RoanProfileAuthStatus {
  return getRoanProfileAuthStatusFromProfile(ensureActiveRoanProfile(userDataPath), userDataPath)
}

export async function connectCurrentRoanProfile(
  userDataPath: string,
  openBrowser: (url: string) => Promise<void>,
  mayCommit?: CloudSessionCommitGuards['mayCommit']
): Promise<ConnectCurrentRoanProfileResult> {
  const active = ensureActiveRoanProfile(userDataPath)
  if (isRoanCloudDevAuthEnabled()) {
    const list = connectDevRoanCloudProfile(active, userDataPath)
    return {
      status: 'connected',
      auth: getCurrentRoanProfileAuthStatus(userDataPath),
      activeProfileId: list.activeProfileId,
      profiles: list.profiles
    }
  }

  const configState = getRoanCloudAuthConfig()
  if (!configState.configured) {
    return {
      status: 'unconfigured',
      auth: getRoanProfileAuthStatusFromProfile(active, userDataPath)
    }
  }

  const attempt = connectAttempts.beginCloudConnectAttempt()
  const browserWait = new AbortController()
  startRoanCloudSignInProgress(attempt, () => browserWait.abort())
  let respondToBrowser: RoanCloudBrowserReturn['respond'] | undefined
  const finish = (result: ConnectCurrentRoanProfileResult): ConnectCurrentRoanProfileResult => {
    respondToBrowser?.(roanCloudCallbackOutcomeOf(result))
    return result
  }
  try {
    const code = await beginRoanCloudPkceFlow(configState.config, active.profile.id, {
      openBrowser,
      signal: browserWait.signal,
      onAuthorizeUrl: (link) => setRoanCloudSignInLink(attempt, link)
    })
    respondToBrowser = code.respond
    // The browser came back, so its link is spent.
    setRoanCloudSignInLink(attempt, null)
    if (connectAttempts.isCloudConnectAttemptSuperseded(attempt)) {
      return finish({ status: 'cancelled', auth: getCurrentRoanProfileAuthStatus(userDataPath) })
    }
    const exchange = await exchangeRoanCloudAuthCode(configState.config, {
      ...code,
      localProfileId: active.profile.id,
      // Created if missing: a first sign-in may come before anything else wrote it.
      machineId: await loadOrCreateHostInstallationId(userDataPath).catch(() => null)
    })
    const outcome = await commitExchangedCloudSession({
      config: configState.config,
      profileId: active.profile.id,
      userDataPath,
      attempt,
      exchange,
      guards: { mayCommit }
    })
    if (outcome.status === 'cancelled') {
      return finish({ status: 'cancelled', auth: getCurrentRoanProfileAuthStatus(userDataPath) })
    }
    if (outcome.status === 'refused') {
      // The refusal's English, and its code when it has one.
      return finish({
        ...outcome,
        status: 'failed',
        auth: getCurrentRoanProfileAuthStatus(userDataPath)
      })
    }
    return finish({
      status: 'connected',
      auth: getCurrentRoanProfileAuthStatus(userDataPath),
      activeProfileId: outcome.list.activeProfileId,
      profiles: outcome.list.profiles
    })
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    if (
      message === 'roan_cloud_auth_timeout' &&
      connectAttempts.isNewestCloudConnectAttempt(attempt)
    ) {
      return finish({ status: 'timed-out', auth: getCurrentRoanProfileAuthStatus(userDataPath) })
    }
    if (
      message === 'roan_cloud_auth_timeout' ||
      message === 'roan_cloud_auth_denied' ||
      message === 'roan_cloud_auth_cancelled'
    ) {
      return finish({ status: 'cancelled', auth: getCurrentRoanProfileAuthStatus(userDataPath) })
    }
    return finish({
      status: 'failed',
      auth: getCurrentRoanProfileAuthStatus(userDataPath),
      error: message
    })
  } finally {
    endRoanCloudSignInProgress(attempt)
  }
}

export async function signOutCurrentRoanProfile(
  userDataPath: string
): Promise<SignOutCurrentRoanProfileResult> {
  // Pending browser sign-ins must not relink after explicit sign-out.
  const signOutEpoch = invalidateOutstandingCloudConnectAttempts()
  const active = ensureActiveRoanProfile(userDataPath)
  const configState = getRoanCloudAuthConfig()
  const session = readCloudSession(active.profile.id, userDataPath)
  // Fence before network I/O so in-flight refreshes cannot save after sign-out.
  invalidateCloudSessionChanges(active.profile.id, userDataPath)
  if (!isRoanCloudDevAuthEnabled() && configState.configured && session.status === 'found') {
    await revokeRoanCloudSession(configState.config, session.session).catch(() => undefined)
  }
  if (connectAttempts.cloudConnectLinkEpoch() > signOutEpoch) {
    const current = ensureActiveRoanProfile(userDataPath)
    return {
      status: 'signed-out',
      auth: getCurrentRoanProfileAuthStatus(userDataPath),
      activeProfileId: current.index.activeProfileId,
      profiles: current.index.profiles
    }
  }
  signOutCloudSession(active.profile.id, userDataPath)
  const list = unlinkRoanProfileFromCloud(active.profile.id, userDataPath)
  try {
    clearRelayRegionPreferenceCache(userDataPath)
  } catch {
    // A leftover latency cache must not fail the sign-out itself.
  }
  return {
    status: 'signed-out',
    auth: getCurrentRoanProfileAuthStatus(userDataPath),
    activeProfileId: list.activeProfileId,
    profiles: list.profiles
  }
}

export async function createCloudLinkedRoanProfile(
  userDataPath: string,
  args: CreateCloudLinkedRoanProfileArgs
): Promise<CreateCloudLinkedRoanProfileResult> {
  const active = ensureActiveRoanProfile(userDataPath)
  const currentAuth = () => getCurrentRoanProfileAuthStatus(userDataPath)
  if (isRoanCloudDevAuthEnabled()) {
    const result = createDevCloudLinkedRoanProfile(active, userDataPath, args)
    if (result.status !== 'created') {
      return {
        status: 'reconnect-required',
        auth: getRoanProfileAuthStatusFromProfile(active, userDataPath)
      }
    }
    return {
      status: 'created',
      auth: currentAuth(),
      activeProfileId: result.list.activeProfileId,
      profiles: result.list.profiles,
      profile: result.list.profile
    }
  }

  const configState = getRoanCloudAuthConfig()
  if (!configState.configured) {
    return {
      status: 'unconfigured',
      auth: getRoanProfileAuthStatusFromProfile(active, userDataPath)
    }
  }
  try {
    const operation = await runWithFreshRoanCloudSession(
      configState.config,
      active,
      userDataPath,
      (session) => createRoanCloudProfile(configState.config, session, args)
    )
    if (operation.status !== 'ok') {
      return { status: 'reconnect-required', auth: currentAuth() }
    }
    const created = operation.value
    const list = createCloudLinkedRoanProfileRecord(
      created.cloud,
      { name: args.name, capabilities: created.capabilities },
      userDataPath
    )
    signInCloudSession(list.profile.id, userDataPath, created)
    return {
      status: 'created',
      auth: currentAuth(),
      activeProfileId: list.activeProfileId,
      profiles: list.profiles,
      profile: list.profile
    }
  } catch (error) {
    return {
      status: 'failed',
      auth: currentAuth(),
      error: error instanceof Error ? error.message : String(error)
    }
  }
}

export async function selectCurrentRoanProfileOrg(
  userDataPath: string,
  orgId: string
): Promise<SelectRoanProfileOrgResult> {
  const active = ensureActiveRoanProfile(userDataPath)
  const currentAuth = () => getCurrentRoanProfileAuthStatus(userDataPath)
  if (isRoanCloudDevAuthEnabled()) {
    const result = selectDevRoanCloudOrg(active, userDataPath, orgId)
    if (result.status !== 'updated') {
      return {
        status: 'reconnect-required',
        auth: getRoanProfileAuthStatusFromProfile(active, userDataPath)
      }
    }
    return {
      status: 'selected',
      auth: currentAuth(),
      activeProfileId: result.list.activeProfileId,
      profiles: result.list.profiles
    }
  }

  const configState = getRoanCloudAuthConfig()
  if (!configState.configured) {
    return {
      status: 'unconfigured',
      auth: getRoanProfileAuthStatusFromProfile(active, userDataPath)
    }
  }
  try {
    const list = await selectCloudOrg({
      config: configState.config,
      active,
      userDataPath,
      orgId
    })
    if (!list) {
      return { status: 'reconnect-required', auth: currentAuth() }
    }
    return {
      status: 'selected',
      auth: currentAuth(),
      activeProfileId: list.activeProfileId,
      profiles: list.profiles
    }
  } catch (error) {
    return {
      status: 'failed',
      auth: currentAuth(),
      error: error instanceof Error ? error.message : String(error)
    }
  }
}
