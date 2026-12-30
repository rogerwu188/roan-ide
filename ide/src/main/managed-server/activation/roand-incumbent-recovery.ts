/** Restore changed state only after proven slot exit and operator consent: a launched RPC server may have created terminals the stopped host cannot census, making the snapshot stale. Use the same rule for failure and crash recovery. */
import { execRoandStateMutation } from '../host-state/roand-state-mutation-exec'
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import type { ServeReadiness } from '../../server/serve-readiness'
import { RELAY_REMOTE_DIR } from '../install/remote-install-root'
import { ROAND_STATE_SNAPSHOT_DIR, type RoandActivationRecord } from './roand-activation-record'
import type { RoandSnapshotVerdict } from './roand-activation-transaction'
import type {
  RoandCandidateProcess,
  RoandCandidateStop
} from './roand-foreground-candidate-process'
import {
  clearRoandStateSnapshotMembersCommand,
  compareRoandStateSnapshotCommand,
  roandSnapshotIsUnchanged,
  parseRoandSnapshotRestore,
  restoreRoandStateSnapshotCommand
} from '../host-state/roand-state-snapshot'
import { execRoandRemote } from '../install/roand-remote-runtime-control'
import {
  dataRootOwnerAdmission,
  ensureRoandSlotServing,
  launchRoandSlot,
  quiesceInterruptedRoandSlot,
  type RoandSlotIdentity,
  type RoandSlotOptions
} from './roand-recovery-slot'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import { ROAND_RECOVERY_CHANGED_STATE_CODE } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'

export type RoandIncumbentRecoveryOptions = RoandSlotOptions & {
  /** The operator accepted restoring the snapshot over state a launched build changed. */
  acceptChangedState?: boolean
  /** A foreground supervisor starts the recovered slot itself. */
  skipIncumbentLaunch?: boolean
  /** The base tarball a standalone cutover started from (including a newer manual base over an older record); resolved only when an undo needs it. */
  fallbackIncumbent?: (recordBefore: RoandActivationRecord) => Promise<RoandSlotIdentity | null>
  /** Stops the journaled foreground candidate, and only that process, before a transaction is reconciled. */
  stopForegroundCandidate?: (candidate: RoandCandidateProcess) => Promise<RoandCandidateStop>
  /** True only while that journaled foreground candidate is the last owner the state had: nothing but its start can have changed it. */
  changedOnlyByCandidate?: (candidate: RoandCandidateProcess) => Promise<boolean>
  /** Excludes every other reader and writer of the state while it is checked and replaced. */
  holdExclusiveState?: <T>(run: () => Promise<T>) => Promise<T>
}

type RoandIncumbentRecovery =
  | { outcome: 'restored'; readiness: ServeReadiness | null }
  | { outcome: 'refused'; verdict: 'live' | 'unverifiable'; code: string; reason: string }

export function roandSnapshotPath(options: RoandSlotOptions, dirName: string): string {
  return joinRemotePath(
    options.host,
    options.remoteHome,
    RELAY_REMOTE_DIR,
    ROAND_STATE_SNAPSHOT_DIR,
    dirName
  )
}

/** Unverifiable steps throw so the caller retains the fence. */
export async function recoverRoandIncumbent(
  options: RoandIncumbentRecoveryOptions,
  input: {
    transactionStartedAt: string
    launchedVersion: string | null
    incumbent: RoandSlotIdentity | null
    restoreState: RoandSnapshotVerdict | null
    /** Rollback may restore a different snapshot from the launched slot's starting state. */
    launchedFromState?: RoandSnapshotVerdict | null
    /** This run itself proved both slots exited, so no fresh liveness probe is needed. */
    slotsProvenExited?: boolean
    candidateProcess?: RoandCandidateProcess
  }
): Promise<RoandIncumbentRecovery> {
  // With no state to check or replace there is nothing to exclude anyone from.
  const hold = (input.restoreState && options.holdExclusiveState) || ((run) => run())
  // The ownership probe and the replacement share one hold, so no owner can arrive between them.
  const refusal = await hold(async () => {
    const quiescence =
      input.slotsProvenExited || !input.restoreState
        ? 'exited'
        : await quiesceInterruptedRoandSlot(options, input.launchedVersion, input.incumbent)
    // With no incumbent there is no older reader to protect; the record names nothing to serve.
    if (quiescence === 'exited' && input.restoreState && input.incumbent) {
      // Slot PID files say nothing about a foreground server, so the profile's own owner records must be clear.
      const owner = options.holdExclusiveState
        ? await dataRootOwnerAdmission(options, input.incumbent.remoteDir)
        : null
      if (owner && owner.decision !== 'proceed') {
        return {
          outcome: 'refused',
          verdict: 'live',
          code: owner.code,
          reason: owner.reason
        } as const
      }
      const decision = input.launchedVersion
        ? await decideChangedStateRestore(
            options,
            input.launchedFromState ?? input.restoreState,
            input.candidateProcess
          )
        : 'restore'
      if (decision !== 'restore' && decision !== 'unchanged') {
        return decision
      }
      // A launched slot that left its starting state untouched still sits on a root to replace.
      if (decision === 'restore' || input.launchedFromState) {
        await restoreState(options, input.restoreState)
      }
    }
    return null
  })
  if (refusal) {
    return refusal
  }
  if (!input.incumbent || options.skipIncumbentLaunch) {
    return { outcome: 'restored', readiness: null }
  }
  return {
    outcome: 'restored',
    readiness: input.slotsProvenExited
      ? await launchRoandSlot(options, input.incumbent)
      : await ensureRoandSlotServing(options, input.incumbent)
  }
}

async function decideChangedStateRestore(
  options: RoandIncumbentRecoveryOptions,
  state: RoandSnapshotVerdict,
  candidate: RoandCandidateProcess | undefined
): Promise<'unchanged' | 'restore' | Extract<RoandIncumbentRecovery, { outcome: 'refused' }>> {
  if (state.state === 'captured') {
    const snapshotDir = roandSnapshotPath(options, state.dirName)
    // A lost read-only comparison can conservatively mean changed.
    const comparison = await execRoandRemote(
      options,
      compareRoandStateSnapshotCommand(
        options.host,
        options.userDataDir,
        snapshotDir,
        roandRemoteBaseDir(options.host, options.remoteHome)
      )
    ).catch(() => '')
    if (roandSnapshotIsUnchanged(comparison)) {
      return 'unchanged'
    }
  }
  // An uncommitted foreground candidate served nobody, so what it alone wrote needs no consent to discard.
  if (
    options.acceptChangedState ||
    (candidate && (await options.changedOnlyByCandidate?.(candidate)))
  ) {
    return 'restore'
  }
  const retained =
    state.state === 'captured' ? ` at ${roandSnapshotPath(options, state.dirName)}` : ''
  return {
    outcome: 'refused',
    verdict: 'unverifiable',
    code: ROAND_RECOVERY_CHANGED_STATE_CODE,
    reason:
      'The launched build is stopped, but it changed profile state (or the change could not be ' +
      'checked), so the previous build was not restarted against it and this host serves ' +
      'nothing. Recover to restore the prelaunch snapshot' +
      `${retained} and restart the previous build; terminals the launched build started keep ` +
      'running but drop out of the restored state.'
  }
}

async function restoreState(options: RoandSlotOptions, state: RoandSnapshotVerdict): Promise<void> {
  if (state.state === 'pending') {
    throw new Error('The interrupted transaction has no durable snapshot verdict.')
  }
  const command =
    state.state === 'captured'
      ? restoreRoandStateSnapshotCommand(
          options.host,
          options.userDataDir,
          roandSnapshotPath(options, state.dirName),
          roandRemoteBaseDir(options.host, options.remoteHome)
        )
      : clearRoandStateSnapshotMembersCommand(
          options.host,
          options.userDataDir,
          roandRemoteBaseDir(options.host, options.remoteHome)
        )
  const restored = parseRoandSnapshotRestore(await execRoandStateMutation(options, command))
  if (restored !== 'restored') {
    throw new Error(`The prelaunch state could not be restored (${restored}).`)
  }
}
