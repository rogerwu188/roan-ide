import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import { randomUUID } from 'node:crypto'
import type { RoandRollbackOptions, RoandRollbackResult } from '../install/roand-remote-rollback'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'
import { withRolledBackVersion } from '../activation/roand-activation-record'
import { writeRoandActivationRecord } from '../activation/roand-activation-record-store'
import { launchAndJudgeRoandSlot } from '../activation/roand-candidate-launch-verdict'
import { assessRoandRollback } from './roand-rollback-safety'
import { ROAND_LOG_FILENAME } from '../install/roand-remote-host-support'
import {
  captureRoandStateSnapshotCommand,
  roandRollbackRescueDirName,
  parseRoandSnapshotCapture,
  parseRoandSnapshotPresence,
  parseRoandSnapshotRestore,
  probeRoandStateSnapshotCommand,
  restoreRoandStateSnapshotCommand
} from '../host-state/roand-state-snapshot'
import {
  newestStateMtimeCommand,
  parseNewestStateMtimeSeconds
} from '../host-state/roand-state-newest-mtime'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import type { RoandActivationLockControl } from '../activation/roand-activation-lock'
import {
  rollbackStartingState,
  type RoandRollbackTransaction
} from '../activation/roand-activation-transaction'
import {
  createRoandRollbackTransaction,
  withRoandRollbackPhase,
  withRoandRollbackRescue
} from '../activation/roand-activation-transaction-transitions'
import { writeRoandActivationTransaction } from '../activation/roand-activation-transaction-store'
import {
  ROLLBACK_STALE_COUNT,
  rollbackLiveChatRefusal,
  rollbackRecountRefusal
} from './roand-rollback-admission'
import { createRoandManagedStopRequest } from './roand-managed-remote-stop'
import { runFencedStop } from '../activation/roand-fenced-stop'
import { execRoandRemoteOr, withoutAbortSignal } from '../install/roand-remote-runtime-control'
import { execRoandStateMutationOr } from '../host-state/roand-state-mutation-exec'
import {
  roandSlotDir,
  resolveRoandSlotIdentity,
  type RoandSlotIdentity
} from '../activation/roand-recovery-slot'
import { roandSnapshotPath } from '../activation/roand-incumbent-recovery'
import {
  putTransactionIncumbentBack,
  restoreAfterRejectedCandidate
} from '../activation/roand-transaction-incumbent'
import {
  readRoandRollbackBarrierTarget,
  rollbackBarrierRefusal,
  stopIncumbentBehindTerminalBarrier
} from './roand-rollback-terminal-barrier'
import { withRoandLogTail } from '../install/roand-remote-log-tail'
import { errorMessage } from '../../../shared/errors/error-message'

async function stateWritesSinceActivation(options: RoandRollbackOptions): Promise<boolean | null> {
  const activatedAtSeconds = Math.floor(Date.parse(options.record.activatedAt ?? '') / 1000)
  if (!Number.isFinite(activatedAtSeconds)) {
    return null
  }
  const newest = parseNewestStateMtimeSeconds(
    await execRoandRemoteOr(
      options,
      newestStateMtimeCommand(
        options.host,
        options.userDataDir,
        roandRemoteBaseDir(options.host, options.remoteHome)
      )
    )
  )
  return newest === null ? null : newest >= activatedAtSeconds
}

export async function rollbackRoandLocked(
  options: RoandRollbackOptions,
  lock: RoandActivationLockControl
): Promise<RoandRollbackResult> {
  const liveChats = rollbackLiveChatRefusal(options.census)
  if (liveChats) {
    return liveChats
  }
  const now = options.now ?? ((): Date => new Date())
  const snapshot = options.record.snapshot
  const presence = snapshot
    ? parseRoandSnapshotPresence(
        await execRoandRemoteOr(
          options,
          probeRoandStateSnapshotCommand(
            options.host,
            roandSnapshotPath(options, snapshot.dirName),
            roandRemoteBaseDir(options.host, options.remoteHome)
          )
        )
      )
    : 'absent'
  const safety = assessRoandRollback({
    record: options.record,
    snapshotPresent: presence === 'unverifiable' ? null : presence === 'present',
    census: options.census,
    targetDaemonProtocol: options.targetDaemonProtocol,
    stateWritesSinceActivation: await stateWritesSinceActivation(options)
  })
  if (safety.safety === 'unsafe') {
    return { outcome: 'refused', code: safety.code, reason: safety.reason }
  }
  if (!snapshot || !options.record.active) {
    return {
      outcome: 'refused',
      code: 'roand_rollback_no_active',
      reason: 'No roand version is active on this host, so there is nothing to roll back from.'
    }
  }
  let incumbent: RoandSlotIdentity
  try {
    incumbent = await resolveRoandSlotIdentity(options, options.record.active)
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    return {
      outcome: 'refused',
      code: 'roand_rollback_active_identity_unverifiable',
      reason: `The active roand identity could not be verified: ${errorMessage(error)} Nothing was changed.`
    }
  }

  const barrierTarget = await readRoandRollbackBarrierTarget(options, incumbent.version)
  if (barrierTarget.state === 'refused') {
    return { outcome: 'refused', code: barrierTarget.code, reason: barrierTarget.reason }
  }
  const startedAt = now()
  let transaction: RoandRollbackTransaction = createRoandRollbackTransaction({
    transactionId: randomUUID(),
    incumbentVersion: incumbent.version,
    targetVersion: safety.target,
    recordBefore: options.record,
    recordAfter: withRolledBackVersion(options.record, startedAt),
    rescueDirName: roandRollbackRescueDirName(incumbent.version, startedAt.getTime()),
    now: startedAt
  })
  const fenced = await runFencedStop({
    admissionFenceId: barrierTarget.fencedManagedStop ? transaction.transactionId : undefined,
    recountCensus: options.recountCensus,
    releaseIncumbentAdmission: options.releaseIncumbentAdmission,
    now: () => now().getTime(),
    refuse: (census) => rollbackRecountRefusal(census, barrierTarget.fencedManagedStop),
    prepare: (deadline) => {
      if (deadline !== undefined) {
        lock.retainOnError()
        transaction = {
          ...transaction,
          stopRequest: createRoandManagedStopRequest(
            barrierTarget.context,
            transaction.transactionId,
            deadline
          )
        }
      }
      return writeRoandActivationTransaction(options, transaction)
    },
    stale: () => ROLLBACK_STALE_COUNT,
    stop: (stillFenced) => {
      lock.retainOnError()
      // Cancellation after mutation could strand a stopped host; finish or recover instead.
      options = withoutAbortSignal(options)
      // Pre-lock census can go stale; the fenced stop supplies the terminal-safety proof.
      return stopIncumbentBehindTerminalBarrier(
        options,
        transaction.stopRequest ??
          createRoandManagedStopRequest(barrierTarget.context, transaction.transactionId),
        stillFenced
      )
    },
    // Withdrawn stops leave the incumbent serving and needing admission reopened.
    stopMayHaveBeenSent: (barrier) => barrier.state !== 'withdrawn'
  })
  if ('refused' in fenced) {
    return fenced.refused
  }
  const blocked = rollbackBarrierRefusal(fenced.stopped)
  if (blocked) {
    if (blocked.retainFence) {
      lock.retain()
    }
    const recovered = blocked.restartIncumbent
      ? ` ${await putIncumbentBack(options, lock, transaction, incumbent)}`
      : ''
    return { outcome: blocked.outcome, code: blocked.code, reason: blocked.reason + recovered }
  }
  transaction = withRoandRollbackPhase(transaction, 'incumbent-stopped', now())
  await writeRoandActivationTransaction(options, transaction)

  const rescue = parseRoandSnapshotCapture(
    await execRoandStateMutationOr(
      options,
      captureRoandStateSnapshotCommand(
        options.host,
        options.userDataDir,
        roandSnapshotPath(options, transaction.rescue.dirName),
        roandRemoteBaseDir(options.host, options.remoteHome)
      )
    )
  )
  if (rescue === 'failed') {
    const recovered = await putIncumbentBack(options, lock, transaction, incumbent)
    return {
      outcome: 'failed',
      code: 'roand_rollback_rescue_snapshot_failed',
      reason:
        'The current state could not be preserved in a rescue snapshot, so the data root was ' +
        `not replaced. ${recovered}`
    }
  }
  transaction = withRoandRollbackRescue(transaction, rescue, now())
  await writeRoandActivationTransaction(options, transaction)

  // Restore before launching: older builds must never load newer state.
  const restored = parseRoandSnapshotRestore(
    await execRoandStateMutationOr(
      options,
      restoreRoandStateSnapshotCommand(
        options.host,
        options.userDataDir,
        roandSnapshotPath(options, snapshot.dirName),
        roandRemoteBaseDir(options.host, options.remoteHome)
      )
    )
  )
  if (restored !== 'restored') {
    const recovered = await putIncumbentBack(options, lock, transaction, incumbent)
    return {
      outcome: 'failed',
      code: 'roand_rollback_restore_failed',
      reason: `The pre-activation snapshot could not be restored (${restored}). ${recovered}`
    }
  }
  transaction = withRoandRollbackPhase(transaction, 'rollback-state-restored', now())
  await writeRoandActivationTransaction(options, transaction)

  const targetDir = roandSlotDir(options, safety.target)
  const { verdict, launchError } = await launchAndJudgeRoandSlot(options, {
    remoteInstallDir: targetDir,
    fullVersion: safety.target,
    buildHash: options.targetBuildHash
  })
  if (verdict.decision === 'reject') {
    const reason =
      launchError === undefined
        ? verdict.reason
        : `It failed while starting: ${errorMessage(launchError)}`
    const recovered = await restoreAfterRejectedCandidate(options, lock, {
      launchedDir: targetDir,
      launchedVersion: safety.target,
      transactionStartedAt: transaction.startedAt,
      incumbent,
      restoreState: rescueVerdict(transaction),
      launchedFromState: rollbackStartingState(transaction)
    })
    return {
      outcome: 'failed',
      code: launchError === undefined ? verdict.code : 'roand_rollback_target_launch_failed',
      reason: await withRoandLogTail(
        options,
        targetDir,
        `The rollback target ${safety.target} did not come up healthy: ${reason} ${recovered} ` +
          `Its stderr is at ${joinRemotePath(options.host, targetDir, ROAND_LOG_FILENAME)}.`
      )
    }
  }

  // Until target readiness is proven, active must still identify the recoverable incumbent.
  transaction = withRoandRollbackPhase(transaction, 'target-ready', now())
  await writeRoandActivationTransaction(options, transaction)
  await writeRoandActivationRecord(options, transaction.recordAfter)
  return {
    outcome: 'rolled-back',
    target: safety.target,
    discarded: safety.safety === 'lossy' ? safety.discards : [],
    verdict
  }
}

type RestoreState = Parameters<typeof putTransactionIncumbentBack>[2]['restoreState']

function rescueVerdict(transaction: RoandRollbackTransaction): RestoreState {
  return transaction.rescue.state === 'pending' ? null : transaction.rescue
}

async function putIncumbentBack(
  options: RoandRollbackOptions,
  lock: RoandActivationLockControl,
  transaction: RoandRollbackTransaction,
  incumbent: RoandSlotIdentity
): Promise<string> {
  const failure = await putTransactionIncumbentBack(options, lock, {
    transactionStartedAt: transaction.startedAt,
    launchedVersion: null,
    incumbent,
    restoreState: rescueVerdict(transaction)
  })
  return failure ?? `roand ${incumbent.version} was restored and is serving again.`
}
