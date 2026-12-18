/** Ends a cutover on one proven slot. */
import { join } from 'node:path'
import type { RoandPendingActivationIntent } from '../../../../shared/remote-runtime/serve-supervisor/roand-supervised-update-handoff'
import type { RoandActivationLockControl } from '../../../../main/managed-server/activation/roand-activation-lock'
import type {
  RoandActivationRecord,
  RoandBaseIdentity,
  RoandStateSnapshot
} from '../../../../main/managed-server/activation/roand-activation-record'
import type { RoandActivateTransaction } from '../../../../main/managed-server/activation/roand-activation-transaction'
import type {
  RoandSlotIdentity,
  RoandSlotOptions
} from '../../../../main/managed-server/activation/roand-recovery-slot'
import {
  putTransactionIncumbentBack,
  readRemoteRoandBuildHash,
  resolveRoandSlotIdentity,
  withActivatedVersion,
  withRoandActivationCandidateReady,
  writeRoandActivationRecord,
  writeRoandActivationTransaction
} from '../../../../main/managed-server/roand-serve-update-runtime'
import { baseOutranksActiveSlot, readBaseTarballManifest } from './serve-roand-slot-selection'
import { supervisedRoandRecoveryOptions } from './serve-roand-recovery-options'
import {
  clearRoandUpdateFailureNotice,
  writeRoandUpdateFailureNotice
} from './serve-roand-pending-intent'

/** Identifies the build to return to on rollback, matching boot selection when a newer base tarball outranks the record. */
export async function resolveCutoverIncumbent(options: {
  appRoot: string
  fromVersion: string
  recordBefore: RoandActivationRecord
  slotOpts: RoandSlotOptions
}): Promise<{
  incumbent: RoandSlotIdentity
  previousBase?: RoandBaseIdentity
  effectiveRecordBefore: RoandActivationRecord
}> {
  const { recordBefore, slotOpts } = options
  const base = await readBaseTarballManifest(options.appRoot)
  const incumbentIsBase = !recordBefore.active || baseOutranksActiveSlot(base, recordBefore)
  const recorded = incumbentIsBase ? base?.appVersion : recordBefore.activeAppVersion
  if (recorded !== options.fromVersion) {
    throw new Error(
      `server ${options.fromVersion} asked for the update, but the profile records ${recorded ?? 'no build'}.`
    )
  }
  if (!incumbentIsBase && recordBefore.active) {
    return {
      incumbent: await resolveRoandSlotIdentity(slotOpts, recordBefore.active),
      effectiveRecordBefore: recordBefore
    }
  }
  if (!base) {
    throw new Error('the base tarball manifest is missing.')
  }
  const remoteDir = join(options.appRoot, 'roand')
  const buildHash = await readRemoteRoandBuildHash(slotOpts, remoteDir)
  return {
    incumbent: { version: base.roandVersion, remoteDir, buildHash },
    previousBase: { roandVersion: base.roandVersion, buildHash },
    effectiveRecordBefore: { ...recordBefore, active: null, activeAppVersion: undefined }
  }
}

/** Journal first, then the record: a crash between the two is finished by recovery, never undone. */
export async function commitActivatedRoandSlot(options: {
  slotOpts: RoandSlotOptions
  userDataPath: string
  intent: RoandPendingActivationIntent
  recordBefore: RoandActivationRecord
  snapshot: RoandStateSnapshot | null
  transaction: RoandActivateTransaction
  /** The base build a first cutover replaces; boot rollback returns to it only against this identity. */
  previousBase: RoandBaseIdentity | undefined
}): Promise<void> {
  const now = new Date()
  const recordAfter = withActivatedVersion(
    options.recordBefore,
    options.intent.candidateVersion,
    options.snapshot,
    now,
    options.intent.candidateAppVersion,
    options.previousBase
  )
  await writeRoandActivationTransaction(
    options.slotOpts,
    withRoandActivationCandidateReady(options.transaction, recordAfter, now)
  )
  await writeRoandActivationRecord(options.slotOpts, recordAfter)
  // A notice from an earlier attempt at this version would contradict the commit.
  await clearRoandUpdateFailureNotice(options.userDataPath).catch(() => undefined)
}

/**
 * The candidate never committed, so the snapshot is put back over anything it wrote, under the
 * profile's exclusive admission. If another owner is live or the restore cannot be done, fence,
 * journal and snapshot stay and nothing is started.
 */
export async function settleUnactivatedRoandCandidate(options: {
  slotOpts: RoandSlotOptions
  userDataPath: string
  intent: RoandPendingActivationIntent
  transaction: RoandActivateTransaction
  incumbent: RoandSlotIdentity
  /** False while the candidate was never spawned, so there is no state to compare. */
  launched: boolean
  lock: RoandActivationLockControl
  why: string
}): Promise<{ restored: true } | { restored: false; reason: string }> {
  const { intent, transaction } = options
  const failure = await putTransactionIncumbentBack(
    supervisedRoandRecoveryOptions({ ...options.slotOpts, userDataPath: options.userDataPath }),
    options.lock,
    {
      transactionStartedAt: transaction.startedAt,
      launchedVersion: options.launched ? intent.candidateVersion : null,
      incumbent: options.incumbent,
      restoreState: options.launched ? transaction.snapshot : null,
      candidateProcess: transaction.candidateProcess
    },
    // This run saw only its own child exit; whether anything else owns the profile is probed afresh.
    false
  )
  const reason = failure
    ? `Update to ${intent.candidateAppVersion} failed (${options.why}) and candidate slot ` +
      `${intent.candidateVersion} is stopped, but the previous build was not restored: ${failure} ` +
      `The activation fence, journal and snapshot ${transaction.snapshot.dirName} are retained.`
    : `Update to ${intent.candidateAppVersion} failed and was rolled back to ${intent.fromVersion}: ${options.why}`
  await writeRoandUpdateFailureNotice(options.userDataPath, intent.candidateAppVersion, reason)
  return failure ? { restored: false, reason } : { restored: true }
}
