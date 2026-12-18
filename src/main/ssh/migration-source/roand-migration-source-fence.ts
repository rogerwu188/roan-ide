/** Persist journal, fence, then profile flush before remote calls. Crashes may leave a non-authoritative stale journal; a fence without a journal requires destination evidence before release. */
import { randomUUID } from 'node:crypto'
import { getManagedRoandFenceEnvironmentId } from '../../../shared/remote-runtime/ssh/managed-roand-ssh-owner'
import type { RoandMigrationBlocker } from '../../../shared/roand-migration/roand-migration-preflight'
import {
  ROAND_MIGRATION_SOURCE_CUTOVER_VERSION,
  type RoandMigrationSourceCutover
} from '../../../shared/roand-migration/roand-migration-source-cutover'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import { assertRoandMigrationRequestFits } from '../../managed-server/migration/catalog/roand-migration-request-budget'
import { createRoandMigrationManifest } from '../../persistence/migrating-roand-catalog/source/catalog/roand-migration-manifest-export'
import {
  findRoandMigrationSourceCutoverForTarget,
  removeRoandMigrationSourceCutover,
  writeRoandMigrationSourceCutover
} from '../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import {
  confirmRoandMigrationTerminalsUnderFence,
  type RoandMigrationTerminalVerdict
} from './roand-migration-terminal-gate'
import type { SshTargetRoandClaims } from '../targets/ssh-target-roand-claims'
import {
  isBlockingRoandMigrationBlocker,
  preflightRoandMigrationExport,
  type RoandMigrationPreflightStore
} from '../targets/ssh-target-roand-preflight'
import { roandMigrationRefusalReason } from '../../managed-server/migration/cutover/roand-migration-refusal-reason'
import {
  preservesRoandMigrationBridgedPanes,
  type RoandMigrationPaneLeasePredicate
} from './roand-migration-bridged-panes'

export const ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS = 'roand_migration_leave_behind_terminals'
export const ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS_REASON =
  'Move anyway needs every terminal on this host closed first, and ROAN IDE could not confirm they all exited. Close them, or end them on the host, then connect again.'

export type RoandMigrationFenceState =
  | { state: 'none' }
  | { state: 'fenced'; cutover: RoandMigrationSourceCutover }
  /** Empty-host deploys record provisioning intent instead of a migration journal. */
  | { state: 'owned-by-deploy'; environmentId: string }
  /** Unexplained ownership requires recovery, never automatic release. */
  | { state: 'fenced-unverifiable'; environmentId: string }
  /** Stale journals grant no staging authority. */
  | { state: 'stale-journal'; cutover: RoandMigrationSourceCutover }

/** Throws when the journal cannot be read: an unreadable record keeps the host fenced. */
export function resolveRoandMigrationFence(
  userDataPath: string,
  target: SshTarget
): RoandMigrationFenceState {
  const cutover = findRoandMigrationSourceCutoverForTarget(userDataPath, target.id)
  const ownerEnvironmentId = getManagedRoandFenceEnvironmentId(target)
  if (cutover) {
    return ownerEnvironmentId === cutover.destinationEnvironmentId &&
      target.generation === cutover.sshTargetGeneration
      ? { state: 'fenced', cutover }
      : { state: 'stale-journal', cutover }
  }
  if (!ownerEnvironmentId) {
    return { state: 'none' }
  }
  return target.roandProvisioning
    ? { state: 'owned-by-deploy', environmentId: ownerEnvironmentId }
    : { state: 'fenced-unverifiable', environmentId: ownerEnvironmentId }
}

export type RoandMigrationFenceResult =
  | { outcome: 'fenced'; cutover: RoandMigrationSourceCutover; resumed: boolean }
  | {
      outcome: 'refused'
      verdict: 'live' | 'unverifiable'
      code: string
      reason: string
      blockers?: RoandMigrationBlocker[]
    }

export async function fenceRoandMigrationSource(args: {
  userDataPath: string
  store: RoandMigrationPreflightStore
  claims: SshTargetRoandClaims
  targetId: string
  destinationEnvironmentId: string
  destinationName: string
  terminalProof: RoandMigrationTerminalVerdict
  isBridgedPaneLease?: RoandMigrationPaneLeasePredicate
  now?: () => Date
  signal?: AbortSignal
}): Promise<RoandMigrationFenceResult> {
  const target = args.store.getSshTarget(args.targetId)
  if (!target) {
    return refuse('unverifiable', 'roand_migration_target_not_found', 'The SSH host is gone.')
  }
  const existing = resolveRoandMigrationFence(args.userDataPath, target)
  if (existing.state === 'fenced') {
    return existing.cutover.destinationEnvironmentId === args.destinationEnvironmentId
      ? { outcome: 'fenced', cutover: existing.cutover, resumed: true }
      : refuse('live', 'roand_migration_in_progress', 'Another migration holds this SSH host.')
  }
  if (existing.state !== 'none') {
    return refuse(
      'unverifiable',
      `roand_migration_${existing.state.replaceAll('-', '_')}`,
      fenceStateReason(existing)
    )
  }
  const proof = args.terminalProof
  if (proof.verdict !== 'exited' && proof.verdict !== 'bridged') {
    return refuse(proof.verdict, 'roand_migration_terminals', proof.reason)
  }
  const preflight = preflightRoandMigrationExport(
    args.store,
    target.id,
    undefined,
    proof.verdict === 'bridged' ? proof.bridgedPtyIds : []
  )
  if (!preflight.claimable) {
    return {
      ...refuse(
        // Only a proven blocker reads live; one that is merely unanswered stays unverifiable.
        preflight.blockers
          .filter(isBlockingRoandMigrationBlocker)
          .every((blocker) => blocker.category === 'live-or-unverifiable')
          ? 'unverifiable'
          : 'live',
        'roand_migration_preflight_blocked',
        roandMigrationRefusalReason(preflight.blockers)
      ),
      blockers: preflight.blockers
    }
  }
  const generation = args.claims.ensureGeneration(target.id)
  const now = (args.now ?? (() => new Date()))().toISOString()
  const manifest = createRoandMigrationManifest(
    args.store,
    { ...target, generation },
    { migrationId: randomUUID(), destinationEnvironmentId: args.destinationEnvironmentId }
  )
  if (
    proof.verdict === 'bridged' &&
    target.managedServerLeaveBehind &&
    !preservesRoandMigrationBridgedPanes(
      manifest.payload,
      args.store.getSshRemotePtyLeases(target.id),
      proof.bridgedPtyIds,
      args.isBridgedPaneLease
    )
  ) {
    return refuse(
      proof.relayVerdict,
      ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS,
      ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS_REASON
    )
  }
  // Reject before journaling so an unsendable manifest cannot pin the fence.
  assertRoandMigrationRequestFits({ manifest })
  const cutover: RoandMigrationSourceCutover = {
    version: ROAND_MIGRATION_SOURCE_CUTOVER_VERSION,
    migrationId: manifest.migrationId,
    phase: 'source-fenced',
    startedAt: now,
    updatedAt: now,
    destinationEnvironmentId: args.destinationEnvironmentId,
    destinationName: args.destinationName,
    sshTargetId: target.id,
    sshTargetGeneration: generation,
    manifestSha256: manifest.manifestSha256,
    provenPtyIds: proof.verdict === 'exited' ? proof.provenPtyIds : [],
    ...(proof.verdict === 'bridged' ? { bridgedPtyIds: proof.bridgedPtyIds } : {}),
    // Capture before commit; this journaled export is the evidence of what the destination receives.
    manifest
  }
  writeRoandMigrationSourceCutover(args.userDataPath, cutover)
  args.claims.fenceForMigration(target.id, args.destinationEnvironmentId, generation)
  await args.claims.flush(args.signal)
  // Recheck under fence for terminals started after the original proof.
  const underFence = confirmRoandMigrationTerminalsUnderFence(
    args.store,
    target.id,
    args.terminalProof
  )
  if (underFence.verdict !== 'exited' && underFence.verdict !== 'bridged') {
    await releaseUnstagedFence(args, cutover)
    return refuse(underFence.verdict, 'roand_migration_terminals', underFence.reason)
  }
  return { outcome: 'fenced', cutover, resumed: false }
}

type FenceReleaseArgs = { userDataPath: string; claims: SshTargetRoandClaims; signal?: AbortSignal }

async function releaseUnstagedFence(
  args: FenceReleaseArgs,
  cutover: RoandMigrationSourceCutover
): Promise<void> {
  if (cutover.phase !== 'source-fenced') {
    throw new Error('roand_migration_fence_release_after_stage')
  }
  await releaseRoandMigrationFence(args, cutover)
}

/** Drop owner before journal so an interrupted release leaves a harmless stale journal, never unexplained ownership. */
export async function releaseRoandMigrationFence(
  args: FenceReleaseArgs,
  cutover: RoandMigrationSourceCutover
): Promise<void> {
  args.claims.release(cutover.sshTargetId, cutover.destinationEnvironmentId)
  await args.claims.flush(args.signal)
  removeRoandMigrationSourceCutover(args.userDataPath, cutover.migrationId)
}

/** Unregistered destinations could stage nothing; registered destinations must prove durable abort instead. */
export async function releaseUndeployedMigrationFence(args: {
  userDataPath: string
  claims: SshTargetRoandClaims
  targetId: string
  isDestinationRegistered: (environmentId: string) => boolean | Promise<boolean>
  signal?: AbortSignal
}): Promise<'released' | 'none'> {
  const cutover = findRoandMigrationSourceCutoverForTarget(args.userDataPath, args.targetId)
  if (!cutover) {
    return 'none'
  }
  if (await args.isDestinationRegistered(cutover.destinationEnvironmentId)) {
    throw new Error('roand_migration_destination_registered')
  }
  await releaseUnstagedFence(args, cutover)
  return 'released'
}

function fenceStateReason(state: RoandMigrationFenceState): string {
  switch (state.state) {
    case 'owned-by-deploy':
      return 'ROAN IDE already runs on this SSH host.'
    case 'fenced-unverifiable':
      return 'This SSH host is held for a migration whose record is missing. Recover it from this host’s ROAN IDE server first.'
    case 'stale-journal':
      return 'A migration record names this SSH host but its fence is gone. Resolve that migration first.'
    case 'fenced':
    case 'none':
      return 'This SSH host is not in a state a migration can start from.'
  }
}

function refuse(
  verdict: 'live' | 'unverifiable',
  code: string,
  reason: string
): Extract<RoandMigrationFenceResult, { outcome: 'refused' }> {
  return { outcome: 'refused', verdict, code, reason }
}
