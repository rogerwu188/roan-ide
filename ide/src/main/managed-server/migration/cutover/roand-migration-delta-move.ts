/** Journal only additions made after conversion to the same server; retain the full journal chain and source rows. Stage conflicts leave the changed mark and source intact; uncertain outcomes keep the journal for resume. */
import {
  ROAND_MIGRATION_SOURCE_CUTOVER_VERSION,
  type RoandMigrationSourceCutover
} from '../../../../shared/roand-migration/roand-migration-source-cutover'
import type { RoandDeltaMoveResult } from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { recordManagedRoandMigration } from '../../../../shared/remote-runtime/host-store/runtime-environment-managed-roand-store'
import type { KnownRuntimeEnvironment } from '../../../../shared/remote-runtime/host-catalog/runtime-environments'
import type { SshTarget } from '../../../../shared/remote-runtime/ssh/ssh-types'
import type { Store } from '../../../persistence/loading-store/store'
import {
  abortRoandMigrationCutover,
  commitRoandMigrationDestination,
  type RoandMigrationCutoverContext,
  type RoandMigrationDestinationCatalog
} from './roand-migration-cutover-coordinator'
import {
  findRoandMigrationSourceCutoverForTarget,
  listRoandMigrationCutoverChainForTarget,
  removeRoandMigrationSourceCutover,
  writeRoandMigrationSourceCutover
} from '../../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import {
  committedRoandMigrationChain,
  roandDeltaSourceStore,
  planRoandDeltaMove,
  unfinishedRoandDelta,
  type RoandDeltaMovePlan
} from './roand-migration-delta-plan'
import { assertRoandMigrationRequestFits } from '../catalog/roand-migration-request-budget'
import { retainRoandMigrationSource } from '../../../persistence/migrating-roand-catalog/retained-source/roand-migration-source-retention'
import {
  assessRoandMigrationTerminals,
  type RoandMigrationTerminalVerdict,
  retireProvenExitedLeases,
  type CensusHostRelayTerminals
} from '../../../ssh/migration-source/roand-migration-terminal-gate'
import {
  currentRoandSourceFingerprint,
  roandCatalogFingerprint,
  unmovedRoandSourceRows,
  withKeptRoandSourceRows
} from '../../../persistence/migrating-roand-catalog/retained-source/roand-retained-source'
import { collectRoandMigrationSourceCatalog } from '../../../persistence/migrating-roand-catalog/source/catalog/roand-source-catalog'
import type { SshTargetRoandClaims } from '../../../ssh/targets/ssh-target-roand-claims'
import { roandMigrationRefusalReason } from './roand-migration-refusal-reason'
import { errorMessage } from '../../../../shared/errors/error-message'

type RoandDeltaMoveArgs = {
  userDataPath: string
  store: Store
  claims: SshTargetRoandClaims
  target: SshTarget
  environment: KnownRuntimeEnvironment
  /** Build the destination after opening its tunnel: re-pairing during open can replace commit credentials. */
  connectDestination: () => Promise<RoandMigrationDestinationCatalog>
  /** Host census proves exit or identifies terminals preserved by the legacy bridge. */
  censusHost?: CensusHostRelayTerminals | null
  /** Serialize journal-through-commit with all other lifecycle changes to this host. */
  runTargetLifecycle: <T>(targetId: string, operation: () => Promise<T>) => Promise<T>
  now?: () => Date
}

export async function runRoandDeltaMove(args: RoandDeltaMoveArgs): Promise<RoandDeltaMoveResult> {
  const { userDataPath, store, target } = args
  const now = args.now ?? (() => new Date())
  const plan = planRoandDeltaMove(userDataPath, store, target, { now })
  // Capture baseline with the manifest before awaiting so both describe the same source.
  const planned = currentRoandSourceFingerprint(store, target)
  if (!plan.resumes && plan.added.length === 0) {
    return refuse('roand_delta_nothing_new', 'An older build added nothing new to move.')
  }
  if (plan.blockers.length > 0) {
    return {
      ...refuse('roand_migration_preflight_blocked', roandMigrationRefusalReason(plan.blockers)),
      blockers: plan.blockers
    }
  }
  if (!plan.resumes) {
    // Reject before journaling or an unsendable delta could pin the fence permanently.
    assertRoandMigrationRequestFits({ manifest: plan.manifest })
  }
  const terminals = await assessRoandMigrationTerminals(store, target.id, args.censusHost)
  if (terminals.verdict !== 'exited' && terminals.verdict !== 'bridged') {
    return refuse('roand_migration_terminals', terminals.reason)
  }
  const settled: SettledTerminals = terminals
  retireProvenExitedLeases(store, target.id, terminals)
  return args.runTargetLifecycle(target.id, async () => {
    // Another move may have journaled or finished while waiting for the lifecycle lock.
    const changedAt = store.getSshTarget(target.id)?.roandFence?.sourceChangedAt
    const head = findRoandMigrationSourceCutoverForTarget(userDataPath, target.id)
    if (!changedAt || head?.migrationId !== (plan.resumes ?? plan.head).migrationId) {
      return refuse('roand_delta_superseded', 'Another move of this host ran first.')
    }
    // Source remains writable before fencing; edits during census must not silently become the manifest's baseline.
    if (!plan.resumes && planned !== currentRoandSourceFingerprint(store, target)) {
      return refuse(
        'roand_delta_source_changed',
        'This host changed while the move was starting. Try the move again.'
      )
    }
    const cutover = plan.resumes ?? journalDelta(args, plan, planned, settled, now)
    return commitDelta(args, plan, cutover, changedAt, now)
  })
}

type SettledTerminals = Extract<RoandMigrationTerminalVerdict, { verdict: 'exited' | 'bridged' }>

function journalDelta(
  args: RoandDeltaMoveArgs,
  plan: RoandDeltaMovePlan,
  planned: string,
  terminals: SettledTerminals,
  now: () => Date
): RoandMigrationSourceCutover {
  const timestamp = now().toISOString()
  const cutover: RoandMigrationSourceCutover = {
    version: ROAND_MIGRATION_SOURCE_CUTOVER_VERSION,
    migrationId: plan.manifest.migrationId,
    phase: 'source-fenced',
    startedAt: timestamp,
    updatedAt: timestamp,
    destinationEnvironmentId: plan.environmentId,
    destinationName: plan.head.destinationName,
    sshTargetId: args.target.id,
    sshTargetGeneration: plan.head.sshTargetGeneration,
    manifestSha256: plan.manifest.manifestSha256,
    provenPtyIds: terminals.verdict === 'exited' ? terminals.provenPtyIds : [],
    // COMPAT(legacy-relay-bridge): a move leaves relay terminals running for the bridge too.
    ...(terminals.verdict === 'bridged' ? { bridgedPtyIds: terminals.bridgedPtyIds } : {}),
    supersedesMigrationId: plan.head.migrationId,
    // Retained rows must match the whole source captured with this manifest.
    sourceBaselineFingerprint: planned,
    manifest: plan.manifest
  }
  writeRoandMigrationSourceCutover(args.userDataPath, cutover)
  return cutover
}

async function commitDelta(
  args: RoandDeltaMoveArgs,
  plan: RoandDeltaMovePlan,
  cutover: RoandMigrationSourceCutover,
  changedAt: string,
  now: () => Date
): Promise<RoandDeltaMoveResult> {
  const { userDataPath, store, target } = args
  // Clear the changed mark and freeze source for the move.
  store.updateSshTarget(target.id, { roandFence: { environmentId: plan.environmentId } })
  await args.claims.flush()
  // Record before any new/resumed commit so rollback cannot cross the migration.
  await recordManagedRoandMigration(userDataPath, plan.environmentId, now().toISOString())
  let destination: RoandMigrationDestinationCatalog
  try {
    destination = await args.connectDestination()
  } catch (error) {
    // No request reached the server; keep the journal for later resume.
    await restoreChangedMark(args, cutover, changedAt)
    throw error
  }
  const context: RoandMigrationCutoverContext = {
    userDataPath,
    store: plan.source,
    freshSource: () => roandDeltaSourceStore(store, target, plan.moved, cutover.manifest),
    claims: args.claims,
    destination,
    now
  }
  try {
    const committed = await commitRoandMigrationDestination(context, cutover.migrationId)
    if (committed.phase !== 'destination-committed' && committed.phase !== 'source-retired') {
      throw new Error(`roand_migration_commit_not_proven:${committed.phase}`)
    }
  } catch (error) {
    const released = await releaseUncommittedDelta(args, context, cutover, changedAt)
    if (released === 'released') {
      return refuse('roand_delta_refused_by_server', errorMessage(error))
    }
    if (released === 'kept') {
      throw error
    }
  }
  await retainRoandMigrationSource(userDataPath, cutover.migrationId, store, now)
  return { outcome: 'moved', migrationId: cutover.migrationId }
}

/** Release only on proven destination absence; otherwise retain journal for resume. Restore the host's changed mark either way. */
async function releaseUncommittedDelta(
  args: RoandDeltaMoveArgs,
  context: RoandMigrationCutoverContext,
  cutover: RoandMigrationSourceCutover,
  changedAt: string
): Promise<'released' | 'committed' | 'kept'> {
  const restoreMark = (): Promise<void> => restoreChangedMark(args, cutover, changedAt)
  try {
    const result = await abortRoandMigrationCutover(context, cutover.migrationId, async () => {
      // Restore the mark first so a crash during journal removal leaves a resumable marked host.
      await restoreMark()
      removeRoandMigrationSourceCutover(args.userDataPath, cutover.migrationId)
    })
    return result.outcome === 'released' ? 'released' : 'committed'
  } catch {
    await restoreMark()
    return 'kept'
  }
}

async function restoreChangedMark(
  args: Pick<RoandDeltaMoveArgs, 'store' | 'claims'>,
  cutover: RoandMigrationSourceCutover,
  changedAt: string
): Promise<void> {
  args.store.updateSshTarget(cutover.sshTargetId, {
    roandFence: { environmentId: cutover.destinationEnvironmentId, sourceChangedAt: changedAt }
  })
  await args.claims.flush()
}

/** Keep older-build changes only in retained profile rows. */
export async function keepRoandServerVersion(args: {
  userDataPath: string
  store: Store
  claims: SshTargetRoandClaims
  target: SshTarget
}): Promise<void> {
  const environmentId = args.target.roandFence?.environmentId
  const chain = listRoandMigrationCutoverChainForTarget(args.userDataPath, args.target.id)
  if (unfinishedRoandDelta(chain)) {
    // Unfinished moves may already have copied rows; only commit/abort can decide.
    throw new Error('roand_delta_move_unfinished')
  }
  const head = committedRoandMigrationChain(chain).at(-1)
  if (!environmentId || !args.target.roandFence?.sourceChangedAt || !head) {
    throw new Error('roand_delta_not_changed')
  }
  const current = collectRoandMigrationSourceCatalog(args.store, args.target)
  const unmoved = unmovedRoandSourceRows(current, committedRoandMigrationChain(chain))
  writeRoandMigrationSourceCutover(args.userDataPath, {
    ...withKeptRoandSourceRows(head, unmoved),
    // Explicit reconcile accepts the current retained source as the new baseline.
    sourceBaselineFingerprint: roandCatalogFingerprint(current)
  })
  args.store.updateSshTarget(args.target.id, { roandFence: { environmentId } })
  await args.claims.flush()
}

function refuse(
  code: string,
  reason: string
): Extract<RoandDeltaMoveResult, { outcome: 'refused' }> {
  return { outcome: 'refused', code, reason }
}
