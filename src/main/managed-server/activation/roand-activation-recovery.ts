// Reconcile interrupted transactions to the recorded slot and state; retain the fence whenever ownership remains unproven.
import type { ServeReadiness } from '../../server/serve-readiness'
import {
  planRoandTransactionRecovery,
  type RoandActivationTransaction
} from './roand-activation-transaction'
import { readRoandActivationTransaction } from './roand-activation-transaction-store'
import {
  readRoandActivationRecord,
  writeRoandActivationRecord
} from './roand-activation-record-store'
import {
  roandActivationFenceExists,
  withStaleRoandActivationRecoveryLock
} from './roand-activation-lock'
import { RemoteInstallLockBusyError } from '../install/remote-install-lock'
import {
  dataRootOwnerAdmission,
  ensureRoandSlotServing,
  roandSlotDir,
  resolveRoandSlotIdentity
} from './roand-recovery-slot'
import { reconcileRoandDecommission } from '../lifecycle/roand-decommission-recovery'
import { recoverFencedRoandStop } from '../lifecycle/roand-decommission-stop'
import {
  recoverRoandIncumbent,
  type RoandIncumbentRecoveryOptions
} from './roand-incumbent-recovery'
import type { RoandManagedRefusal } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { resumeInterruptedRoandCandidate } from './roand-interrupted-candidate-resume'
import { errorMessage } from '../../../shared/errors/error-message'
import { isRoandLaunchFailure } from './roand-launch-failure'
import {
  clearRoandActivationFailure,
  lastRoandActivationFailure
} from './roand-activation-failure-note'

export type RoandActivationRecoveryResult =
  | { outcome: 'none' }
  | { outcome: 'pending'; code: string; reason: string }
  | {
      outcome: 'recovered'
      resolution: 'committed' | 'restored-incumbent'
      activeVersion: string | null
      readiness: ServeReadiness | null
    }
  /** A launch failure behind an unverifiable refusal still ended a run. */
  | (RoandManagedRefusal & { launchFailure?: Error })

type RoandActivationRecoveryOptions = RoandIncumbentRecoveryOptions

export const ROAND_RECOVERY_UNVERIFIABLE_CODE = 'roand_recovery_unverifiable'

/** Both pre-fence answers, read moments ago on this connect; they only skip the same two reads. */
export type RoandActivationIdlePreRead = { transactionAbsent: boolean; fenceOpen: boolean }

export async function recoverInterruptedRoandActivation(
  options: RoandActivationRecoveryOptions,
  preRead?: RoandActivationIdlePreRead
): Promise<RoandActivationRecoveryResult> {
  if (preRead?.transactionAbsent && preRead.fenceOpen) {
    return { outcome: 'none' }
  }
  try {
    if (
      !(await readRoandActivationTransaction(options)) &&
      !(await roandActivationFenceExists(options))
    ) {
      return { outcome: 'none' }
    }
    return await withStaleRoandActivationRecoveryLock(options, async (lock) => {
      const transaction = await readRoandActivationTransaction(options)
      if (!transaction) {
        // Interrupted release can remove the journal before the fence; finishing release is enough.
        return { outcome: 'none' }
      }
      const result = await reconcileRoandTransaction(options, transaction)
      if (result.outcome !== 'recovered') {
        lock.retain()
      } else {
        clearRoandActivationFailure(options)
      }
      return result
    })
  } catch (error) {
    if (error instanceof RemoteInstallLockBusyError) {
      // The fence may be the one this desktop's failed run left: its cause is the real error.
      const lastFailure = lastRoandActivationFailure(options)
      const failed = lastFailure
        ? `The last activation from this desktop failed: ${lastFailure} `
        : ''
      return {
        outcome: 'pending',
        code: 'roand_recovery_transaction_still_fresh',
        reason: `The activation fence is held by a run that may still be working. ${failed}Retry after the install lock recovery window.`
      }
    }
    return {
      outcome: 'refused',
      verdict: 'unverifiable',
      code: ROAND_RECOVERY_UNVERIFIABLE_CODE,
      reason:
        `The interrupted activation could not be reconciled safely: ${errorMessage(error)} ` +
        'The host remains fenced.',
      ...(isRoandLaunchFailure(error) ? { launchFailure: error } : {})
    }
  }
}

/** Requires a held fence; unverifiable steps throw to preserve it. */
async function reconcileRoandTransaction(
  options: RoandActivationRecoveryOptions,
  transaction: RoandActivationTransaction
): Promise<RoandActivationRecoveryResult> {
  // Whatever the journal decides next, the child of the lost supervisor must not keep the profile.
  const candidateStop =
    transaction.operation === 'activate' && transaction.candidateProcess
      ? await options.stopForegroundCandidate?.(transaction.candidateProcess)
      : undefined
  const plan = planRoandTransactionRecovery(transaction, await readRoandActivationRecord(options))
  if (plan.action === 'refuse') {
    return { outcome: 'refused', verdict: 'unverifiable', code: plan.code, reason: plan.reason }
  }
  if (plan.action === 'undo' && transaction.operation === 'rollback' && transaction.stopRequest) {
    const stop = await recoverFencedRoandStop(options, transaction.stopRequest)
    if (stop.state === 'unsettled') {
      return {
        outcome: 'refused',
        verdict: stop.verdict,
        code: 'roand_recovery_rollback_stop_unsettled',
        reason: stop.reason
      }
    }
    // Recovery resumes the incumbent without applying the older snapshot.
    if (options.skipIncumbentLaunch) {
      return {
        outcome: 'recovered',
        resolution: 'restored-incumbent',
        activeVersion: transaction.incumbentVersion,
        readiness: null
      }
    }
    return reconcileRoandDecommission(options, {
      action: 'keep-serving',
      version: transaction.incumbentVersion
    })
  }
  if (
    plan.action === 'confirm-decommissioned' ||
    plan.action === 'resume-stop' ||
    plan.action === 'keep-serving'
  ) {
    return reconcileRoandDecommission(options, plan)
  }
  if (plan.action === 'stabilize-committed' || plan.action === 'finish-commit') {
    const activeVersion = plan.action === 'finish-commit' ? plan.record.active : plan.activeVersion
    if (!activeVersion) {
      throw new Error('The committed activation record has no active version.')
    }
    if (candidateStop && candidateStop !== 'exited') {
      // The undo path proves ownership when it quiesces; a committed slot must not be started on less.
      const owner = await dataRootOwnerAdmission(options, roandSlotDir(options, activeVersion))
      if (owner.decision !== 'proceed') {
        return {
          outcome: 'refused',
          verdict: 'unverifiable',
          code: owner.code,
          reason:
            `The committed server ${activeVersion} was not started: its journaled process could ` +
            `not be confirmed stopped (${candidateStop}) and the profile still has an owner. ${owner.reason}`
        }
      }
    }
    if (plan.action === 'finish-commit') {
      await writeRoandActivationRecord(options, plan.record)
    }
    return {
      outcome: 'recovered',
      resolution: 'committed',
      activeVersion,
      readiness: options.skipIncumbentLaunch
        ? null
        : await ensureRoandSlotServing(
            options,
            await resolveRoandSlotIdentity(options, activeVersion)
          )
    }
  }
  let launchFailure: Error | undefined
  if (
    !options.skipIncumbentLaunch &&
    transaction.operation === 'activate' &&
    plan.launchedVersion
  ) {
    const readiness = await resumeInterruptedRoandCandidate(options, transaction)
    if (readiness && 'outcome' in readiness) {
      return readiness
    }
    if (readiness && 'launchFailure' in readiness) {
      launchFailure = readiness.launchFailure
    } else if (readiness) {
      return {
        outcome: 'recovered',
        resolution: 'committed',
        activeVersion: transaction.candidateVersion,
        readiness
      }
    }
  }
  const fallbackIncumbent = await options.fallbackIncumbent?.(transaction.recordBefore)
  const recovery = await recoverRoandIncumbent(options, {
    transactionStartedAt: transaction.startedAt,
    launchedVersion: plan.launchedVersion,
    incumbent:
      fallbackIncumbent ??
      (plan.activeVersion ? await resolveRoandSlotIdentity(options, plan.activeVersion) : null),
    restoreState: plan.restoreState,
    launchedFromState: plan.launchedFromState,
    candidateProcess:
      transaction.operation === 'activate' ? transaction.candidateProcess : undefined
  })
  return recovery.outcome === 'refused'
    ? { ...recovery, ...(launchFailure ? { launchFailure } : {}) }
    : {
        outcome: 'recovered',
        resolution: 'restored-incumbent',
        activeVersion: fallbackIncumbent ? null : plan.activeVersion,
        readiness: recovery.readiness
      }
}
