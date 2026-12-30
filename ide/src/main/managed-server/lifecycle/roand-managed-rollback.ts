import {
  redactRuntimeEnvironment,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'

import type { RoandManagedRollbackResult } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { probeActiveRoandReadiness } from '../activation/roand-active-readiness'
import { CURRENT_ROAND_DAEMON_PROTOCOL } from '../activation/roand-daemon-protocol-crossing'
import {
  managedRoandInstallDir,
  managedRoandSlot,
  resolveLinkedRoandContext
} from './roand-managed-runtime-context'

import { readRemoteRoandBuildHash } from '../install/roand-remote-build-hash'
import { rollbackRoand } from '../install/roand-remote-rollback'
import { collectManagedTerminalCensus } from './roand-terminal-census-client'
import { updateTerminalCounts } from '../activation/roand-fenced-stop'
import { rollbackLiveChatRefusal } from './roand-rollback-admission'
import { findIncompleteManagedRoandMigration } from './roand-managed-migration-status'
import { latestRoandMigrationInto } from '../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-rollback-mark'
import { refreshMaintainedRoandPairing } from './roand-maintenance-pairing-refresh'

import {
  type LifecycleArgs,
  withManagedRoandLifecycle,
  followLaunchedServerPort
} from './roand-managed-lifecycle'

export async function rollbackManagedRoandEnvironment(
  userDataPath: string,
  args: LifecycleArgs
): Promise<RoandManagedRollbackResult> {
  return await withManagedRoandLifecycle(
    userDataPath,
    args.selector,
    async ({ environment, deployment }) => {
      const context = await resolveLinkedRoandContext(environment, deployment, args.signal)
      const record = context.activationRecord
      const target = record.previous
      if (!target) {
        return {
          outcome: 'refused',
          code: 'roand_rollback_no_target',
          reason: 'This server has no previous version to roll back to.'
        }
      }
      const crossing = migrationRollbackRefusal(userDataPath, environment, record.activatedAt)
      if (crossing) {
        return crossing
      }
      const slot = managedRoandSlot(context, deployment.remotePort, args.signal)
      const targetDir = managedRoandInstallDir(context, target)
      const { countFirst, ...recount } = updateTerminalCounts((options) =>
        collectManagedTerminalCensus(userDataPath, environment, record, undefined, options)
      )
      // Recount under lock before rollback stop; this initial census closes no admission.
      const census = await countFirst()
      const chats = rollbackLiveChatRefusal(census)
      if (chats) {
        return chats
      }
      // Require idle because this client cannot prove the older build's daemon protocol attaches to live terminals.
      if (census.liveSessions !== 0) {
        return {
          outcome: 'refused',
          code:
            census.liveSessions === null
              ? 'roand_rollback_census_unavailable'
              : 'roand_rollback_terminals_running',
          reason:
            census.liveSessions === null
              ? 'The server could not count its terminals and kept chats. Retry when it answers.'
              : 'Close any terminals or kept chats on this server before rolling it back.'
        }
      }
      const targetBuildHash = await readRemoteRoandBuildHash(slot, targetDir)
      const result = await rollbackRoand({
        ...slot,
        record,
        census,
        ...recount,
        targetBuildHash,
        targetDaemonProtocol: CURRENT_ROAND_DAEMON_PROTOCOL
      })
      if (result.outcome !== 'rolled-back') {
        return result
      }
      const readiness = await probeActiveRoandReadiness(
        { ...slot, remoteInstallDir: targetDir },
        { buildHash: targetBuildHash, fullVersion: result.target }
      )
      const updated = await refreshMaintainedRoandPairing(userDataPath, environment.id, readiness)
      await followLaunchedServerPort(userDataPath, environment.id)
      return {
        outcome: 'rolled-back',
        environment: redactRuntimeEnvironment(updated),
        activeVersion: result.target,
        discarded: result.discarded
      }
    }
  )
}

/** A post-activation migration is absent from the rollback snapshot; restoring it would discard imported state. */
function migrationRollbackRefusal(
  userDataPath: string,
  environment: KnownRuntimeEnvironment,
  activatedAt: string | null
): RoandManagedRollbackResult | null {
  if (findIncompleteManagedRoandMigration(userDataPath, environment.id)) {
    return {
      outcome: 'refused',
      code: 'roand_rollback_migration_in_progress',
      reason: 'A migration into this server is still running. Finish it before rolling back.'
    }
  }
  const migratedAt = latestRoandMigrationInto(userDataPath, environment)
  if (migratedAt && (activatedAt === null || Date.parse(activatedAt) < Date.parse(migratedAt))) {
    return {
      outcome: 'refused',
      code: 'roand_rollback_crosses_migration',
      reason:
        "The previous version's state predates the projects migrated onto this server; " +
        'rolling back would lose them. Deploy forward instead.'
    }
  }
  return null
}
