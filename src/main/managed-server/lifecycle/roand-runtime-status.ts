import type { RoandManagedRuntimeStatus } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { runTargetLifecycle } from '../../ipc/ssh/ssh-target-lifecycle-queue'
import type { RoandActivationTransaction } from '../activation/roand-activation-transaction'
import { readRoandActivationTransaction } from '../activation/roand-activation-transaction-store'
import {
  requireManagedRoandEnvironment,
  resolveLinkedRoandContext
} from './roand-managed-runtime-context'
import { currentManagedRoandUpdateDeferral } from './roand-managed-update-deferrals'
import { findIncompleteManagedRoandMigration } from './roand-managed-migration-status'
import { collectManagedTerminalCensus } from './roand-terminal-census-client'
import { UNVERIFIABLE_ROAND_TERMINAL_CENSUS } from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { bundledManagedRoandVersion } from './roand-managed-auto-update'
import { availableManagedRoandUpdate } from './roand-managed-update-decision'

/** Read host records without repairing them. */
export async function getManagedRoandRuntimeStatus(
  userDataPath: string,
  selector: string,
  signal?: AbortSignal,
  options: { terminalCensus?: boolean } = {}
): Promise<RoandManagedRuntimeStatus> {
  const { environment, deployment } = await requireManagedRoandEnvironment(userDataPath, selector)
  const { status, record, serverTarget } = await runTargetLifecycle(
    deployment.sshTargetId,
    async () => {
      const context = await resolveLinkedRoandContext(environment, deployment, signal)
      const record = context.activationRecord
      const transaction = await readRoandActivationTransaction({
        conn: context.connection,
        host: context.host,
        remoteHome: context.remoteHome,
        signal
      })
      const status: RoandManagedRuntimeStatus = {
        environmentId: environment.id,
        sshTargetId: context.target.id,
        activeVersion: record.active,
        activeAppVersion: record.active ? (record.activeAppVersion ?? null) : null,
        previousVersion: record.previous,
        activatedAt: record.activatedAt,
        rollbackAvailable: Boolean(record.previous && record.snapshot),
        recovery: transaction ? managedRecoveryStatus(transaction) : null,
        terminals:
          options.terminalCensus === false
            ? UNVERIFIABLE_ROAND_TERMINAL_CENSUS
            : await collectManagedTerminalCensus(userDataPath, environment, record),
        migration: migrationStatus(userDataPath, environment.id),
        deferredUpdate: currentManagedRoandUpdateDeferral(environment.id, record)
      }
      return { status, record, serverTarget: context.serverTarget }
    }
  )
  // Outside the host queue: hashing the local template must not hold up host actions.
  // A local template fault hides only the offer, never the host's status.
  const candidateVersion = await bundledManagedRoandVersion(serverTarget).catch(() => null)
  return {
    ...status,
    availableUpdate: availableManagedRoandUpdate({
      record,
      candidateVersion,
      appVersion: getAppEnvironment().getVersion(),
      deferredCandidateVersion: status.deferredUpdate?.candidateVersion ?? null
    })
  }
}

function managedRecoveryStatus(
  transaction: RoandActivationTransaction
): NonNullable<RoandManagedRuntimeStatus['recovery']> {
  switch (transaction.operation) {
    case 'activate':
      return {
        operation: transaction.operation,
        phase: transaction.phase,
        version: transaction.candidateVersion,
        startedAt: transaction.startedAt
      }
    case 'rollback':
      return {
        operation: transaction.operation,
        phase: transaction.phase,
        version: transaction.targetVersion,
        startedAt: transaction.startedAt
      }
    case 'decommission':
      return {
        operation: transaction.operation,
        phase: transaction.phase,
        version: transaction.activeVersion,
        startedAt: transaction.startedAt
      }
  }
}

function migrationStatus(
  userDataPath: string,
  environmentId: string
): RoandManagedRuntimeStatus['migration'] {
  const migration = findIncompleteManagedRoandMigration(userDataPath, environmentId)
  return migration
    ? { migrationId: migration.migrationId, phase: migration.phase, startedAt: migration.startedAt }
    : null
}
