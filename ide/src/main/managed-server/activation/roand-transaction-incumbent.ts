import type { RoandActivationLockControl } from './roand-activation-lock'
import type { RoandSnapshotVerdict } from './roand-activation-transaction'
import type { RoandCandidateProcess } from './roand-foreground-candidate-process'
import { roandStopFreedTheHost } from '../install/roand-remote-process-control'
import { withoutAbortSignal } from '../install/roand-remote-runtime-control'
import {
  launchRoandSlot,
  roandSlotDir,
  resolveRoandSlotIdentity,
  slotProvenStopped,
  stopRoandSlot,
  ROAND_SLOT_STOP_WAIT_SECONDS,
  type RoandSlotIdentity,
  type RoandSlotOptions
} from './roand-recovery-slot'
import {
  recoverRoandIncumbent,
  type RoandIncumbentRecoveryOptions
} from './roand-incumbent-recovery'
import { errorMessage } from '../../../shared/errors/error-message'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'

/** A stopped incumbent this update never relaunches needs no build hash; an unreadable one must not block it (#52171). */
export async function resolveTransactionIncumbent(
  options: RoandSlotOptions,
  version: string,
  leaveStopped: boolean
): Promise<RoandSlotIdentity | { unverified: string }> {
  try {
    return await resolveRoandSlotIdentity(options, version)
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    return leaveStopped
      ? { version, remoteDir: roandSlotDir(options, version), buildHash: '' }
      : { unverified: errorMessage(error) }
  }
}

const LEFT_STOPPED = (version: string): string =>
  `roand ${version} was not running before this update and could not start, so it was left ` +
  'stopped. ROAN IDE will try the update again.'

/** Return null on proven exit; otherwise retain the fence when a delivered stop may still change the host. */
export async function stopTransactionIncumbent(
  options: RoandSlotOptions,
  incumbent: RoandSlotIdentity,
  lock: RoandActivationLockControl,
  /** Called when the stop signalled a live process: that incumbent was serving and must be relaunched on rollback. */
  onSignalled?: () => void,
  /** The candidate slot, whose runtime can read owner records if the incumbent's broke. */
  candidateDir?: string
): Promise<{ reason: string; stopMayBeUnderway: boolean } | null> {
  const stopped = await stopRoandSlot(options, incumbent.remoteDir, false)
  if (stopped === 'stopped') {
    onSignalled?.()
  }
  if (roandStopFreedTheHost(stopped)) {
    return null
  }
  // No stop was sent: a slot that died before readiness (or exec) has no PID to agree with (#52171).
  if (
    (stopped === 'unknown' || stopped === 'no-pid') &&
    (await slotProvenStopped(options, incumbent.remoteDir, candidateDir ? [candidateDir] : []))
  ) {
    return null
  }
  // Only a stop that may have been delivered can still change the host; otherwise nothing happened.
  const stopMayBeUnderway = stopped === 'still-running' || stopped === 'unconfirmed'
  if (stopMayBeUnderway) {
    lock.retain()
  }
  return {
    reason:
      `Could not verify that roand ${incumbent.version} exited within ` +
      `${ROAND_SLOT_STOP_WAIT_SECONDS}s (${stopped}).`,
    stopMayBeUnderway
  }
}

export async function restartAfterSnapshotFailure(
  options: RoandSlotOptions,
  incumbent: RoandSlotIdentity,
  lock: RoandActivationLockControl,
  /** The incumbent was proven not running and could not start before this update (#52171). */
  leaveStopped = false
): Promise<string> {
  if (leaveStopped) {
    // Nothing changed the state and nothing ran before; relaunching a known-failing slot would only retain the fence.
    lock.recovered()
    return LEFT_STOPPED(incumbent.version)
  }
  try {
    await launchRoandSlot(withoutAbortSignal(options), incumbent)
    lock.recovered()
    return `roand ${incumbent.version} was restarted and is serving again.`
  } catch (error) {
    lock.retain()
    return `restarting roand ${incumbent.version} failed: ${errorMessage(error)} This host requires recovery.`
  }
}

/** Restore changed state and incumbent only after both slots prove exit; refusal retains the fence. */
export async function putTransactionIncumbentBack(
  options: RoandIncumbentRecoveryOptions,
  lock: RoandActivationLockControl,
  input: {
    transactionStartedAt: string
    launchedVersion: string | null
    incumbent: RoandSlotIdentity | null
    restoreState: RoandSnapshotVerdict | null
    launchedFromState?: RoandSnapshotVerdict | null
    candidateProcess?: RoandCandidateProcess
  },
  /** False when the caller saw only its own child exit: the slots are then probed again. */
  slotsProvenExited = true
): Promise<string | null> {
  try {
    const recovery = await recoverRoandIncumbent(withoutAbortSignal(options), {
      ...input,
      slotsProvenExited
    })
    if (recovery.outcome === 'refused') {
      lock.retain()
      return recovery.reason
    }
    lock.recovered()
    return null
  } catch (error) {
    lock.retain()
    return `Restoring the previous version failed: ${errorMessage(error)} This host requires recovery.`
  }
}

/** Stop the rejected candidate before safely restoring incumbent state. */
export async function restoreAfterRejectedCandidate(
  options: RoandSlotOptions,
  lock: RoandActivationLockControl,
  input: {
    launchedDir: string
    launchedVersion: string
    transactionStartedAt: string
    incumbent: RoandSlotIdentity | null
    restoreState: RoandSnapshotVerdict | null
    launchedFromState?: RoandSnapshotVerdict | null
    /** See restartAfterSnapshotFailure: restore state, but do not relaunch an unstartable incumbent. */
    leaveIncumbentStopped?: boolean
  }
): Promise<string> {
  const { launchedDir, leaveIncumbentStopped, ...restore } = input
  const stopped = await stopRoandSlot(withoutAbortSignal(options), launchedDir, true).catch(
    (error: unknown) => `unverifiable: ${errorMessage(error)}`
  )
  if (stopped !== 'stopped' && stopped !== 'already-exited') {
    lock.retain()
    return (
      `roand ${input.launchedVersion} could not be confirmed stopped (${stopped}), so nothing ` +
      'was restored over state it may still own. This host requires recovery.'
    )
  }
  const failure = await putTransactionIncumbentBack(
    leaveIncumbentStopped ? { ...options, skipIncumbentLaunch: true } : options,
    lock,
    restore
  )
  return (
    failure ??
    (input.incumbent && leaveIncumbentStopped
      ? LEFT_STOPPED(input.incumbent.version)
      : input.incumbent
        ? `roand ${input.incumbent.version} was restarted and is serving again.`
        : 'No previous version was active, so this host is now serving nothing.')
  )
}
