// Resume journaled migrations after lost contact; source rows stay authoritative until proven commit.
// Retain source rows afterwards for downgrade compatibility.
import { randomUUID } from 'node:crypto'
import type { RoandManagedConversionResult } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type { RoandMigrationSourceCutover } from '../../../shared/roand-migration/roand-migration-source-cutover'
import { recordManagedRoandMigration } from '../../../shared/remote-runtime/host-store/runtime-environment-managed-roand-store'
import { listEnvironments } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import {
  getRoandSshDeployment,
  redactRuntimeEnvironment,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { runTargetLifecycle } from '../../ipc/ssh/ssh-target-lifecycle-queue'
import { environmentMatchesManagedRoandCutover } from './roand-managed-migration-status'
import { requireManagedRoandInfrastructure } from './roand-managed-runtime-context'
import { ensureRoandManagedTunnel } from './roand-managed-tunnel'
import {
  commitRoandMigrationDestination,
  type RoandMigrationDestinationCatalog
} from '../migration/cutover/roand-migration-cutover-coordinator'
import {
  findRoandMigrationSourceCutoverForTarget,
  removeRoandMigrationJournalsForDestination
} from '../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import type { CensusHostRelayTerminals } from '../../ssh/migration-source/roand-migration-terminal-gate'
import { createManagedRoandEnvironment } from './roand-runtime-deployment'
import { createSshRelayMigrationSource } from '../../ssh/migration-source/roand-migration-ssh-relay-source'
import {
  leaveBehindClearsRoandMigrationBlockers,
  onlyLeavableRoandMigrationBlockers
} from '../../ssh/targets/ssh-target-roand-preflight'
import { ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS_REASON } from '../../ssh/migration-source/roand-migration-source-fence'
import type { RoandMigrationPaneLeasePredicate } from '../../ssh/migration-source/roand-migration-bridged-panes'
import { retainRoandMigrationSource } from '../../persistence/migrating-roand-catalog/retained-source/roand-migration-source-retention'
import {
  enableMovedRoandAutomations,
  type EnableServerAutomation
} from '../../persistence/migrating-roand-catalog/retained-source/roand-migration-moved-automations'
import {
  linkedRoandMigrationCutoverPort,
  linkedRoandMigrationProjects,
  linkServerHeldRepositories
} from '../migration/linking/roand-migration-repository-link'
import type { RoandServerRepository } from '../migration/linking/roand-server-repositories'
import type { RoandServerFolderCatalog } from '../migration/linking/roand-server-folder-workspaces'

export type RoandManagedConversionArgs = {
  sshTargetId: string
  name: string
  censusHost?: ((target: SshTarget) => ReturnType<CensusHostRelayTerminals>) | null
  isBridgedPaneLease?: RoandMigrationPaneLeasePredicate
  destinationFor: (environment: KnownRuntimeEnvironment) => RoandMigrationDestinationCatalog
  /** Link matching host paths to existing server projects. */
  serverRepositoriesFor?: (environment: KnownRuntimeEnvironment) => Promise<RoandServerRepository[]>
  /** Link folder workspaces already present from earlier moves. */
  serverFolderCatalogFor?: (
    environment: KnownRuntimeEnvironment
  ) => Promise<RoandServerFolderCatalog>
  releaseDirectSession?: (sshTargetId: string) => Promise<void>
  /** Re-enables moved automations that ran on this desktop. */
  serverAutomationEnablerFor?: (environment: KnownRuntimeEnvironment) => EnableServerAutomation
  now?: () => Date
  signal?: AbortSignal
}

export async function convertSshTargetToManagedRoand(
  userDataPath: string,
  args: RoandManagedConversionArgs
): Promise<RoandManagedConversionResult> {
  const fenced = await fenceOrResume(userDataPath, args)
  if ('outcome' in fenced) {
    return fenced
  }
  const deployed = await createManagedRoandEnvironment(userDataPath, {
    name: fenced.destinationName,
    sshTargetId: fenced.sshTargetId,
    migration: true,
    signal: args.signal
  })
  if (deployed.outcome === 'deferred') {
    return deployed // Retain fence and journal for a later resume.
  }
  const environment = (await listEnvironments(userDataPath)).find(
    (entry) => entry.id === fenced.destinationEnvironmentId
  )
  if (!environment || !environmentMatchesManagedRoandCutover(environment, fenced)) {
    throw new Error('roand_migration_destination_environment_mismatch')
  }
  // Record before commit so crashes cannot allow rollback across migrated state.
  await recordManagedRoandMigration(
    userDataPath,
    environment.id,
    (args.now ?? (() => new Date()))().toISOString()
  )
  // Tunnel repair may replace pairing credentials; use its returned environment for every request.
  const marked = await ensureRoandManagedTunnel(userDataPath, environment.id)
  const { claims, targetStore } = requireManagedRoandInfrastructure()
  const store = targetStore.getRoandMigrationSource()
  const destination = args.destinationFor(marked)
  const serverRepositoriesFor = args.serverRepositoriesFor
  const serverFolderCatalogFor = args.serverFolderCatalogFor
  let linked: Pick<
    RoandMigrationSourceCutover,
    'linkedRepositoryIds' | 'linkedFolderWorkspaceIds'
  > = {}
  const committed = await runTargetLifecycle(fenced.sshTargetId, async () => {
    const journaled = requireJournaledCutover(userDataPath, fenced)
    const cutover = serverRepositoriesFor
      ? await linkServerHeldRepositories({
          userDataPath,
          store,
          claims,
          cutover: journaled,
          destination,
          serverRepositories: () => serverRepositoriesFor(marked),
          ...(serverFolderCatalogFor
            ? { serverFolderCatalog: () => serverFolderCatalogFor(marked) }
            : {}),
          now: args.now
        })
      : journaled
    linked = cutover
    return commitRoandMigrationDestination(
      {
        userDataPath,
        store,
        claims,
        source: linkedRoandMigrationCutoverPort({ userDataPath, store, claims, cutover }),
        destination,
        now: args.now
      },
      cutover.migrationId
    )
  })
  if (committed.phase !== 'destination-committed' && committed.phase !== 'source-retired') {
    throw new Error(`roand_migration_commit_not_proven:${committed.phase}`)
  }
  let automationsLeftDisabled = 0
  if (committed.phase === 'destination-committed') {
    await retainRoandMigrationSource(userDataPath, committed.migrationId, store, args.now)
    if (args.serverAutomationEnablerFor) {
      automationsLeftDisabled = await enableMovedRoandAutomations(
        userDataPath,
        committed.migrationId,
        args.serverAutomationEnablerFor(marked)
      ).catch((error: unknown) => {
        console.warn('[ssh] Could not re-enable moved automations:', error)
        return 0
      })
    }
  }
  const linkedProjects = linkedRoandMigrationProjects(store, linked)
  return {
    outcome: 'converted',
    environment: redactRuntimeEnvironment(marked),
    migrationId: committed.migrationId,
    ...(linkedProjects.length > 0 ? { linkedProjects } : {}),
    ...(automationsLeftDisabled > 0 ? { automationsLeftDisabled } : {})
  }
}

async function fenceOrResume(
  userDataPath: string,
  args: RoandManagedConversionArgs
): Promise<
  RoandMigrationSourceCutover | Extract<RoandManagedConversionResult, { outcome: 'refused' }>
> {
  const { claims, targetStore } = requireManagedRoandInfrastructure()
  const target = targetStore.getTarget(args.sshTargetId)
  if (!target) {
    return refuse('unverifiable', 'roand_migration_target_not_found', 'The SSH host is gone.')
  }
  const store = targetStore.getRoandMigrationSource()
  const censusHost = args.censusHost
  const source = createSshRelayMigrationSource({
    userDataPath,
    store,
    claims,
    target,
    censusHost: censusHost ? () => censusHost(target) : null,
    isBridgedPaneLease: args.isBridgedPaneLease
  })
  const existing = source.resolveFence()
  if (existing.state === 'fenced') {
    return existing.cutover
  }
  const stale = existing.state === 'stale-journal' ? existing.cutover : null
  if (stale && !(await isRegistered(userDataPath, stale.destinationEnvironmentId))) {
    removeRoandMigrationJournalsForDestination(
      userDataPath,
      target.id,
      stale.destinationEnvironmentId
    )
  }
  const converted = (await listEnvironments(userDataPath)).some(
    (environment) => getRoandSshDeployment(environment)?.sshTargetId === target.id
  )
  if (converted) {
    return refuse('live', 'roand_migration_already_managed', 'ROAN IDE already runs on this SSH host.')
  }
  // Source fencing rechecks leases after acquisition.
  const terminalProof = await source.assessTerminals()
  if (terminalProof.verdict === 'live' || terminalProof.verdict === 'unverifiable') {
    return refuse(terminalProof.verdict, 'roand_migration_terminals', terminalProof.reason)
  }
  source.retireProvenExitedTerminals(terminalProof)
  await args.releaseDirectSession?.(target.id)
  const result = await runTargetLifecycle(target.id, () =>
    source.acquireFence({
      destinationEnvironmentId: randomUUID(),
      destinationName: args.name,
      terminalProof,
      now: args.now,
      signal: args.signal
    })
  )
  if (result.outcome === 'fenced') {
    return result.cutover
  }
  if (result.blockers?.length) {
    // Surface blocked state in logs because connect shows only the summary reason.
    console.warn(
      '[ssh] Conversion refused by:',
      JSON.stringify(
        result.blockers.map((blocker) =>
          'dependencies' in blocker
            ? { code: blocker.code, dependencies: blocker.dependencies }
            : { code: blocker.code }
        )
      )
    )
  }
  const leavable =
    result.blockers &&
    onlyLeavableRoandMigrationBlockers(result.blockers) &&
    !target.managedServerLeaveBehind
  const canLeaveBehind =
    leavable &&
    leaveBehindClearsRoandMigrationBlockers(
      store,
      target.id,
      terminalProof.verdict === 'bridged' ? terminalProof.bridgedPtyIds : [],
      args.isBridgedPaneLease
    )
  if (leavable && terminalProof.verdict !== 'exited' && !canLeaveBehind) {
    // Leaving tabs behind would strand terminals still served by the legacy bridge.
    return refuse(
      result.verdict,
      result.code,
      `${result.reason} ${ROAND_MIGRATION_LEAVE_BEHIND_TERMINALS_REASON}`
    )
  }
  return {
    ...refuse(result.verdict, result.code, result.reason),
    // Preview confirmation to avoid offering an export the confirmed path would refuse.
    ...(canLeaveBehind ? { canLeaveBehind: true } : {})
  }
}

function requireJournaledCutover(
  userDataPath: string,
  fenced: RoandMigrationSourceCutover
): RoandMigrationSourceCutover {
  const journaled = findRoandMigrationSourceCutoverForTarget(userDataPath, fenced.sshTargetId)
  if (journaled?.migrationId !== fenced.migrationId) {
    throw new Error('roand_migration_source_fence_lost')
  }
  return journaled
}

async function isRegistered(userDataPath: string, environmentId: string): Promise<boolean> {
  return (await listEnvironments(userDataPath)).some(
    (environment) => environment.id === environmentId
  )
}

function refuse(
  verdict: 'live' | 'unverifiable',
  code: string,
  reason: string
): Extract<RoandManagedConversionResult, { outcome: 'refused' }> {
  return { outcome: 'refused', verdict, code, reason }
}
