/** Resume through the original readiness gate before undoing: the candidate may already serve changed state, and stopping it could require operator consent before anything can serve again. */
import type { ServeReadiness } from '../../server/serve-readiness'
import { withActivatedVersion } from './roand-activation-record'
import { writeRoandActivationRecord } from './roand-activation-record-store'
import type { RoandActivateTransaction } from './roand-activation-transaction'
import { writeRoandActivationTransaction } from './roand-activation-transaction-store'
import { withRoandActivationCandidateReady } from './roand-activation-transaction-transitions'
import { RoandActiveReadinessError } from './roand-active-readiness'
import { roandLivenessProvenExited } from '../install/roand-remote-launch'
import {
  ROAND_RECOVERY_CHANGED_STATE_CODE,
  type RoandManagedRefusal
} from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import {
  ensureRoandSlotServing,
  roandSlotDir,
  resolveRoandSlotIdentity,
  slotLiveness
} from './roand-recovery-slot'
import type { RoandIncumbentRecoveryOptions } from './roand-incumbent-recovery'
import { isRoandLaunchFailure } from './roand-launch-failure'

/** Under the held fence, return null (or the candidate's launch failure) for undo; a refusal leaves the host untouched for an operator. */
export async function resumeInterruptedRoandCandidate(
  options: RoandIncumbentRecoveryOptions,
  transaction: RoandActivateTransaction
): Promise<ServeReadiness | RoandManagedRefusal | { launchFailure: Error } | null> {
  const snapshotState = transaction.snapshot.state
  const incumbent = transaction.recordBefore.active
  if (
    transaction.phase !== 'snapshot-captured' ||
    snapshotState === 'pending' ||
    // A serving incumbent holds the port and instance lock; undo keeps it.
    (incumbent !== null &&
      !roandLivenessProvenExited(await slotLiveness(options, roandSlotDir(options, incumbent))))
  ) {
    return null
  }
  const candidate = await resolveRoandSlotIdentity(options, transaction.candidateVersion)
  const candidateLiveness = await slotLiveness(options, candidate.remoteDir)
  // Old journals lack candidate app version, so commit would drop downgrade protection; undo a possibly serving candidate only with consent.
  if (transaction.candidateAppVersion === undefined) {
    if (roandLivenessProvenExited(candidateLiveness) || options.acceptChangedState) {
      return null
    }
    if (candidateLiveness === 'UNKNOWN') {
      throw new Error(`Could not tell whether roand ${transaction.candidateVersion} is running.`)
    }
    return {
      outcome: 'refused',
      verdict: 'live',
      code: ROAND_RECOVERY_CHANGED_STATE_CODE,
      reason:
        `An older ROAN IDE left version ${transaction.candidateVersion} running without finishing ` +
        'its update, and did not record which app started it, so it was neither committed nor ' +
        'stopped. Recover to stop it, restore the prelaunch snapshot and restart the previous ' +
        'build; what it changed is discarded.'
    }
  }
  // Undo must rule out an unprovable candidate before starting another slot.
  if (candidateLiveness === 'UNKNOWN') {
    return null
  }
  let readiness: ServeReadiness
  try {
    readiness = await ensureRoandSlotServing(options, candidate)
  } catch (error) {
    // Only candidate evidence permits undo; unanswered hosts retain the fence.
    if (error instanceof RoandActiveReadinessError && error.verdict !== 'unverifiable') {
      // Undo still follows; the failed candidate launch is a failed run all the same.
      return isRoandLaunchFailure(error) ? { launchFailure: error } : null
    }
    throw error
  }
  const now = new Date()
  const recordAfter = withActivatedVersion(
    transaction.recordBefore,
    transaction.candidateVersion,
    snapshotState === 'captured'
      ? {
          dirName: transaction.snapshot.dirName,
          takenBeforeVersion: transaction.candidateVersion,
          readableByVersion: incumbent,
          takenAt: transaction.startedAt
        }
      : null,
    now,
    transaction.candidateAppVersion ?? undefined
  )
  await writeRoandActivationTransaction(
    options,
    withRoandActivationCandidateReady(transaction, recordAfter, now)
  )
  await writeRoandActivationRecord(options, recordAfter)
  return readiness
}
