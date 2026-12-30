import { getGoverningTeamCapabilities } from '../../../shared/roan-profiles/roan-cloud-team-policy'
import type { RoanCloudCapabilities } from '../../../shared/roan-profiles/roan-cloud-capabilities'
import { randomUUID } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import type {
  RoanProfileCloudSummary,
  RoanProfileListState,
  RoanProfileSummary
} from '../../../shared/roan-profiles/roan-profiles'
import { sanitizeProfileName } from '../profile-index-schema'
import { loadOrCreateProfileIndex, writeProfileIndex } from '../profile-index-store'
import { retainAgentCliLock, hasPendingAgentCliLock } from './profile-agent-cli-lock'
import { getRoanProfileDirectory, getRoanProfileIndexPath } from '../profile-storage-paths'
import {
  artifactCloudCleanupNeedsCommit,
  commitArtifactCloudCleanup,
  completeArtifactCloudCleanupIfCommitted,
  prepareArtifactCloudCleanup
} from './profile-artifact-cloud-cleanup'

export type CreateCloudLinkedRoanProfileRecordResult = RoanProfileListState & {
  profile: RoanProfileSummary
}

function profileInitial(name: string): string {
  return (name.match(/[A-Za-z0-9]/)?.[0] ?? 'C').toUpperCase()
}

function withAgentCliLock(
  profileId: string,
  cloud: RoanProfileCloudSummary,
  caps?: RoanCloudCapabilities,
  previous?: RoanProfileCloudSummary
): RoanProfileCloudSummary {
  const { lastAgentCliLock: _ignored, ...summary } = cloud
  const { userId, cloudProfileId } = summary
  const prior =
    previous?.userId === userId && previous.cloudProfileId === cloudProfileId
      ? previous.lastAgentCliLock
      : undefined
  const team = getGoverningTeamCapabilities(caps)
  if (caps?.refreshedAtSource !== 'server' || (caps.flags.team_settings && !team)) {
    return prior ? { ...summary, lastAgentCliLock: prior } : summary
  }
  const mode = team ? (team.teamPolicy?.agentCliUpdateMode ?? 'unknown') : 'not_governed'
  return { ...summary, lastAgentCliLock: { profileId, userId, cloudProfileId, mode } }
}

function toCloudLinkedProfile(
  profile: RoanProfileSummary,
  cloud: RoanProfileCloudSummary,
  now: number
): RoanProfileSummary {
  return {
    ...profile,
    kind: 'cloud-linked',
    cloud,
    updatedAt: now,
    lastOpenedAt: now
  }
}

function toLocalProfile(profile: RoanProfileSummary, now: number): RoanProfileSummary {
  const { cloud: _cloud, ...localProfile } = profile
  return {
    ...localProfile,
    kind: 'local',
    updatedAt: now,
    lastOpenedAt: now
  }
}

function reconcileCurrentArtifactCloudCleanup(
  profileId: string,
  userDataPath: string,
  currentCloud: RoanProfileCloudSummary | undefined
): void {
  completeArtifactCloudCleanupIfCommitted(profileId, userDataPath, currentCloud)
  if (!artifactCloudCleanupNeedsCommit(profileId, userDataPath, currentCloud)) {
    return
  }
  commitArtifactCloudCleanup(profileId, userDataPath, currentCloud)
  completeArtifactCloudCleanupIfCommitted(profileId, userDataPath, currentCloud)
}

export function createCloudLinkedRoanProfileRecord(
  cloud: RoanProfileCloudSummary,
  args: { name?: string; capabilities?: RoanCloudCapabilities },
  userDataPath: string
): CreateCloudLinkedRoanProfileRecordResult {
  const index = loadOrCreateProfileIndex(userDataPath)
  const now = Date.now()
  const fallbackName = cloud.activeOrgName ?? cloud.displayName ?? cloud.email
  const name = sanitizeProfileName(args.name, fallbackName)
  const id = `cloud-${randomUUID()}`
  const profile: RoanProfileSummary = {
    id,
    name,
    avatar: {
      kind: 'initials',
      initials: profileInitial(name),
      color: 'neutral'
    },
    kind: 'cloud-linked',
    createdAt: now,
    updatedAt: now,
    lastOpenedAt: now,
    cloud: withAgentCliLock(id, cloud, args.capabilities)
  }
  const nextIndex = {
    ...index,
    profiles: [...index.profiles, profile]
  }
  mkdirSync(getRoanProfileDirectory(profile.id, userDataPath), { recursive: true })
  writeProfileIndex(getRoanProfileIndexPath(userDataPath), nextIndex)
  return {
    activeProfileId: nextIndex.activeProfileId,
    profiles: nextIndex.profiles,
    profile
  }
}

export function linkRoanProfileToCloud(
  profileId: string,
  cloud: RoanProfileCloudSummary | undefined,
  userDataPath: string,
  caps?: RoanCloudCapabilities,
  options?: { recordUnexpectedSignout?: boolean }
): RoanProfileListState {
  const index = loadOrCreateProfileIndex(userDataPath)
  const current = index.profiles.find((profile) => profile.id === profileId)
  if (!current) {
    throw new Error('unknown_roan_profile')
  }
  const existing = current.cloud
  const target = cloud ?? existing
  if (!target) {
    return index
  }
  const withLock = withAgentCliLock(profileId, target, caps, existing)
  const recordUnexpectedSignout = !cloud && options?.recordUnexpectedSignout === true
  const existingSignoutEventId = existing?.unexpectedSignoutEventId || undefined
  const linked = recordUnexpectedSignout
    ? { ...withLock, unexpectedSignoutEventId: existingSignoutEventId ?? randomUUID() }
    : withLock
  const indexPath = getRoanProfileIndexPath(userDataPath)
  if (
    !cloud &&
    (!recordUnexpectedSignout || existingSignoutEventId !== undefined) &&
    linked.lastAgentCliLock?.mode === existing?.lastAgentCliLock?.mode &&
    !hasPendingAgentCliLock(indexPath, profileId)
  ) {
    return index
  }
  let cleanup = false
  if (cloud) {
    reconcileCurrentArtifactCloudCleanup(profileId, userDataPath, existing)
    cleanup =
      artifactCloudCleanupNeedsCommit(profileId, userDataPath, cloud) ||
      Boolean(
        existing &&
        (existing.userId !== cloud.userId ||
          existing.cloudProfileId !== cloud.cloudProfileId ||
          (existing.activeOrgId ?? '') !== (cloud.activeOrgId ?? ''))
      )
    if (cleanup) {
      prepareArtifactCloudCleanup(profileId, userDataPath, cloud)
    }
  }
  const updated = cloud
    ? toCloudLinkedProfile(current, linked, Date.now())
    : { ...current, cloud: linked }
  const profiles = index.profiles.map((profile) => (profile === current ? updated : profile))
  try {
    writeProfileIndex(indexPath, { ...index, profiles })
  } catch (error) {
    if (linked.lastAgentCliLock) {
      retainAgentCliLock(
        indexPath,
        current,
        linked.lastAgentCliLock,
        profileId === index.activeProfileId
      )
    }
    throw error
  }
  if (cleanup) {
    commitArtifactCloudCleanup(profileId, userDataPath, cloud)
    completeArtifactCloudCleanupIfCommitted(profileId, userDataPath, cloud)
  }
  return { activeProfileId: index.activeProfileId, profiles }
}

export function unlinkRoanProfileFromCloud(
  profileId: string,
  userDataPath: string
): RoanProfileListState {
  const index = loadOrCreateProfileIndex(userDataPath)
  const currentProfile = index.profiles.find((profile) => profile.id === profileId)
  if (!currentProfile) {
    throw new Error('unknown_roan_profile')
  }
  reconcileCurrentArtifactCloudCleanup(profileId, userDataPath, currentProfile.cloud)
  const now = Date.now()
  let found = false
  const profiles = index.profiles.map((profile) => {
    if (profile.id !== profileId) {
      return profile
    }
    found = true
    return toLocalProfile(profile, now)
  })
  if (!found) {
    throw new Error('unknown_roan_profile')
  }
  prepareArtifactCloudCleanup(profileId, userDataPath, undefined)
  const nextIndex = {
    ...index,
    profiles
  }
  writeProfileIndex(getRoanProfileIndexPath(userDataPath), nextIndex)
  commitArtifactCloudCleanup(profileId, userDataPath, undefined)
  completeArtifactCloudCleanupIfCommitted(profileId, userDataPath, undefined)
  return {
    activeProfileId: nextIndex.activeProfileId,
    profiles: nextIndex.profiles
  }
}
