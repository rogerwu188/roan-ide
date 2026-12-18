import './constants'
import { ROAN_BROWSER_PARTITION } from '../browser/browser-session-partition'
import type { ExecutionHostId } from '../execution-host/execution-host'
import type { HostCopyCode } from '../host-copy/host-copy'
import type { RoanCloudCapabilities } from './roan-cloud-capabilities'
import type { RoanManagedAuthGateState } from './roan-managed-policy'

export const ROAN_PROFILE_INDEX_SCHEMA_VERSION = 1
export const DEFAULT_LOCAL_ROAN_PROFILE_ID = 'local-default'
export const DEFAULT_LOCAL_ROAN_PROFILE_NAME = 'Personal'
export {
  ROAN_PROFILE_AUTH_STATUS_CHANGED_CHANNEL,
  ROAN_PROFILE_SIGN_IN_PROGRESS_CHANGED_CHANNEL
} from './roan-profile-channels'
const LEGACY_ROAN_BROWSER_SESSION_PARTITION_PREFIX = 'persist:roan-browser-session-'

export type RoanProfileAvatar = {
  kind: 'initials'
  initials: string
  color: 'neutral'
}

export type RoanProfileKind = 'local' | 'cloud-linked'

export type RoanProfileCloudSummary = {
  cloudProfileId: string
  userId: string
  email: string
  displayName?: string
  activeOrgId?: string
  activeOrgName?: string
  linkedAt: number
  lastAgentCliLock?: {
    profileId: string
    userId: string
    cloudProfileId: string
    mode: 'not_governed' | 'member' | 'off' | 'remind' | 'auto' | 'unknown'
  }
  /** Persisted when a revoked/rejected session is cleared; cleared on sign-in or explicit sign-out. */
  unexpectedSignoutEventId?: string
}

export type RoanCloudOrgSummary = {
  orgId: string
  name: string
  role?: string
}

export type { RoanCloudCapabilities, RoanCloudCapabilityFlags } from './roan-cloud-capabilities'

export type RoanCloudSessionPersistence = 'none' | 'encrypted' | 'memory-only' | 'dev-plaintext'

export type RoanProfileAuthState = 'local' | 'unconfigured' | 'connected' | 'reconnect-required'

export type RoanProfileAuthStatus = {
  activeProfileId: string
  configured: boolean
  /** Configured ROAN IDE Cloud sign-in origin (e.g. production or staging), when cloud auth is configured. */
  signInOrigin?: string
  state: RoanProfileAuthState
  persistence: RoanCloudSessionPersistence
  cloud?: RoanProfileCloudSummary
  organizations?: RoanCloudOrgSummary[]
  capabilities?: RoanCloudCapabilities
  managedGate?: RoanManagedAuthGateState
  credentialError?: string
  setupMessage?: string
}

export type RoanProfileSummary = {
  id: string
  name: string
  avatar: RoanProfileAvatar
  kind: RoanProfileKind
  createdAt: number
  updatedAt: number
  lastOpenedAt: number
  cloud?: RoanProfileCloudSummary
}

export type RoanProfileIndex = {
  schemaVersion: number
  activeProfileId: string
  profiles: RoanProfileSummary[]
}

export type RoanProfileListState = {
  activeProfileId: string
  profiles: RoanProfileSummary[]
}

export type RoanProfileListResult = RoanProfileListState & {
  // Gate the multi-profile switcher; default builds use one-profile account menus.
  multiProfileUi: boolean
}

export type CreateLocalRoanProfileArgs = {
  name?: string
}

export type CreateLocalRoanProfileResult = RoanProfileListState & {
  profile: RoanProfileSummary
}

export type CreateCloudLinkedRoanProfileArgs = {
  orgId?: string
  name?: string
}

export type SwitchRoanProfileArgs = {
  profileId: string
}

/** A committed switch or move always quits; relaunch-failed means the user must reopen ROAN IDE. */
export type RoanProfileAppExit = 'relaunching' | 'relaunch-failed'

export type SwitchRoanProfileResult = {
  status: 'already-active' | RoanProfileAppExit
}

export type TransferRoanProfileProjectMode = 'move' | 'copy'

export type TransferRoanProfileProjectArgs = {
  sourceProfileId: string
  targetProfileId: string
  repoId: string
  mode: TransferRoanProfileProjectMode
}

export type FindRoanProfileProjectsByPathArgs = {
  path: string
  connectionId?: string | null
  executionHostId?: ExecutionHostId | null
  excludeProfileId?: string | null
}

export type RoanProfileProjectPresence = {
  profileId: string
  profileName: string
  profileKind: RoanProfileKind
  repoId: string
  repoName: string
}

export type FindRoanProfileProjectsByPathResult = {
  projects: RoanProfileProjectPresence[]
}

export type TransferRoanProfileProjectResult =
  | {
      status: 'transferred'
      mode: TransferRoanProfileProjectMode
      sourceProfileId: string
      targetProfileId: string
      sourceRepoId: string
      targetRepoId: string
      targetProjectId: string | null
      appExit?: RoanProfileAppExit
    }
  | {
      status: 'duplicate-target'
      sourceProfileId: string
      targetProfileId: string
      sourceRepoId: string
      duplicateRepoId: string
    }

/** A sign-in in flight; `link` is set only while the browser has not answered yet. */
export type RoanCloudSignInProgress = { link: string | null }

export type ConnectCurrentRoanProfileResult =
  | {
      status: 'connected'
      auth: RoanProfileAuthStatus
      activeProfileId: string
      profiles: RoanProfileSummary[]
    }
  | {
      status: 'unconfigured'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'cancelled'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'timed-out'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'failed'
      auth: RoanProfileAuthStatus
      error: string
      /** A HOST_COPY code for `error`, so a client can show it in its own language. */
      errorCode?: HostCopyCode
      errorParams?: Record<string, string>
    }

export type CreateCloudLinkedRoanProfileResult =
  | {
      status: 'created'
      auth: RoanProfileAuthStatus
      activeProfileId: string
      profiles: RoanProfileSummary[]
      profile: RoanProfileSummary
    }
  | {
      status: 'unconfigured' | 'reconnect-required'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'failed'
      auth: RoanProfileAuthStatus
      error: string
    }

export type SignOutCurrentRoanProfileResult = {
  status: 'signed-out'
  auth: RoanProfileAuthStatus
  activeProfileId: string
  profiles: RoanProfileSummary[]
}

export type SelectRoanProfileOrgArgs = {
  orgId: string
}

export type SelectRoanProfileOrgResult =
  | {
      status: 'selected'
      auth: RoanProfileAuthStatus
      activeProfileId: string
      profiles: RoanProfileSummary[]
    }
  | {
      status: 'unconfigured' | 'reconnect-required'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'failed'
      auth: RoanProfileAuthStatus
      error: string
    }

export type RefreshCurrentRoanProfileAuthResult =
  | {
      status: 'refreshed'
      auth: RoanProfileAuthStatus
      activeProfileId: string
      profiles: RoanProfileSummary[]
    }
  | {
      status: 'local' | 'unconfigured' | 'reconnect-required'
      auth: RoanProfileAuthStatus
    }
  | {
      status: 'failed'
      auth: RoanProfileAuthStatus
      error: string
    }

export function createDefaultLocalRoanProfile(now: number): RoanProfileSummary {
  return {
    id: DEFAULT_LOCAL_ROAN_PROFILE_ID,
    name: DEFAULT_LOCAL_ROAN_PROFILE_NAME,
    avatar: { kind: 'initials', initials: 'P', color: 'neutral' },
    kind: 'local',
    createdAt: now,
    updatedAt: now,
    lastOpenedAt: now
  }
}

function profilePartitionHash(value: string): string {
  let hash = 2166136261
  for (let i = 0; i < value.length; i++) {
    hash ^= value.charCodeAt(i)
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0).toString(16).padStart(8, '0')
}

export function getRoanProfileBrowserPartitionSegment(profileId: string): string {
  const safe = profileId.replace(/[^A-Za-z0-9_-]/g, '_').slice(0, 48) || 'profile'
  return `${safe}-${profilePartitionHash(profileId)}`
}

export function getRoanProfileBrowserDefaultPartition(profileId: string): string {
  if (profileId === DEFAULT_LOCAL_ROAN_PROFILE_ID) {
    return ROAN_BROWSER_PARTITION
  }
  return `persist:roan-profile-${getRoanProfileBrowserPartitionSegment(profileId)}-browser-default`
}

export function getRoanProfileBrowserSessionPartition(
  profileId: string,
  browserSessionProfileId: string
): string {
  if (profileId === DEFAULT_LOCAL_ROAN_PROFILE_ID) {
    return `${LEGACY_ROAN_BROWSER_SESSION_PARTITION_PREFIX}${browserSessionProfileId}`
  }
  return `persist:roan-profile-${getRoanProfileBrowserPartitionSegment(
    profileId
  )}-browser-session-${browserSessionProfileId}`
}
