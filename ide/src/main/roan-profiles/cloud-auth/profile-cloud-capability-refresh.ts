import type { RefreshCurrentRoanProfileAuthResult } from '../../../shared/roan-profiles/roan-profiles'
import { getRoanCloudAuthConfig, isRoanCloudDevAuthEnabled } from './profile-cloud-auth-config'
import { getRoanProfileAuthStatusFromProfile } from './profile-cloud-auth-status'
import {
  refreshRoanCloudCapabilities,
  uploadDesktopReportAfterCapabilityRefresh
} from './profile-cloud-client'
import { ensureActiveRoanProfile } from '../profile-index-store'
import { refreshDevRoanCloudProfile } from './profile-cloud-dev-service'
import {
  commitCloudSessionCapabilities,
  takeCloudSessionTicket,
  type CloudSessionTicket
} from '../cloud-session/profile-cloud-session-owner'
import { runWithFreshRoanCloudSession } from '../cloud-session/profile-cloud-session-refresh'

export async function refreshCurrentRoanProfileAuth(
  userDataPath: string
): Promise<RefreshCurrentRoanProfileAuthResult> {
  const active = ensureActiveRoanProfile(userDataPath)
  const auth = () =>
    getRoanProfileAuthStatusFromProfile(ensureActiveRoanProfile(userDataPath), userDataPath)
  if (!active.profile.cloud) {
    return { status: 'local', auth: auth() }
  }
  if (isRoanCloudDevAuthEnabled()) {
    const result = refreshDevRoanCloudProfile(active, userDataPath)
    if (result.status !== 'updated') {
      return { status: 'reconnect-required', auth: auth() }
    }
    return {
      status: 'refreshed',
      auth: auth(),
      activeProfileId: result.list.activeProfileId,
      profiles: result.list.profiles
    }
  }
  const configState = getRoanCloudAuthConfig()
  if (!configState.configured) {
    return { status: 'unconfigured', auth: auth() }
  }
  try {
    const cloud = active.profile.cloud
    let ticket: CloudSessionTicket | undefined
    const operation = await runWithFreshRoanCloudSession(
      configState.config,
      active,
      userDataPath,
      async (session) => {
        if (
          session.identity &&
          (session.identity.userId !== cloud.userId ||
            session.identity.cloudProfileId !== cloud.cloudProfileId)
        ) {
          throw new Error('roan_cloud_identity_changed_during_capability_refresh')
        }
        // Take the ticket after refresh because refreshing may relink the session.
        ticket = takeCloudSessionTicket(active.profile.id, userDataPath)
        return { session, refresh: await refreshRoanCloudCapabilities(configState.config, session) }
      }
    )
    if (operation.status !== 'ok' || !ticket) {
      return { status: 'reconnect-required', auth: auth() }
    }
    const { refresh, session } = operation.value
    if (
      refresh.cloud &&
      (refresh.cloud.userId !== cloud.userId ||
        refresh.cloud.cloudProfileId !== cloud.cloudProfileId)
    ) {
      throw new Error('roan_cloud_identity_changed_during_capability_refresh')
    }
    const list = commitCloudSessionCapabilities(active.profile.id, userDataPath, ticket, refresh)
    if (!list) {
      return { status: 'reconnect-required', auth: auth() }
    }
    if (list.activeProfileId === active.profile.id) {
      // Reporting is separate so inventory outages do not affect sign-in or policy refresh.
      void uploadDesktopReportAfterCapabilityRefresh(
        configState.config,
        session,
        refresh.capabilities
      ).catch(() => undefined)
    }
    return {
      status: 'refreshed',
      auth: auth(),
      activeProfileId: list.activeProfileId,
      profiles: list.profiles
    }
  } catch (error) {
    return {
      status: 'failed',
      auth: auth(),
      error: error instanceof Error ? error.message : String(error)
    }
  }
}
