/** Journal durably before mutation so interrupted deploys can finish or recover. Release the fence only once the host is provably settled on one slot. */
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import { randomUUID } from 'node:crypto'
import type { RoandDeployOptions, RoandDeployResult } from '../install/roand-remote-deploy'
import { withActivatedVersion } from './roand-activation-record'
import {
  readRoandActivationRecord,
  writeRoandActivationRecord
} from './roand-activation-record-store'
import { launchAndJudgeRoandSlot } from './roand-candidate-launch-verdict'
import { recountLostInProcessCount } from './roand-update-plan'
import {
  asksCandidateForLiveDaemons,
  awaitsCandidateDaemonProbe,
  censusForLockedRecord,
  countedLockedRecord,
  roandUpdatePlanner,
  type RoandUpdatePlan
} from './roand-activation-census'
import { runFencedStop } from './roand-fenced-stop'
import { ROAND_LOG_FILENAME } from '../install/roand-remote-host-support'
import {
  ROAND_SNAPSHOT_SPACE_INSUFFICIENT_CODE,
  roandSnapshotRoomRefusal
} from '../host-state/roand-snapshot-room'
import { roandSnapshotDirName } from '../host-state/roand-state-snapshot'
import { captureRoandActivationSnapshot } from './roand-activation-snapshot-capture'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import { computeLocalRoandBuildHash } from '../install/roand-local-build-hash'
import { preflightRoandCandidate } from './roand-candidate-preflight'
import type { RoandActivationLockControl } from './roand-activation-lock'
import type { RoandActivateTransaction } from './roand-activation-transaction'
import {
  createRoandActivationTransaction,
  withRoandActivationCandidateReady,
  withRoandActivationIncumbentStopped,
  withRoandActivationSnapshot
} from './roand-activation-transaction-transitions'
import { writeRoandActivationTransaction } from './roand-activation-transaction-store'
import { execRoandRemoteOr, withoutAbortSignal } from '../install/roand-remote-runtime-control'
import {
  initialRoandActivationAdmissionCommand,
  parseInitialRoandActivationAdmission
} from './roand-initial-activation-admission'
import { roandSlotDir, type RoandSlotIdentity } from './roand-recovery-slot'
import {
  resolveTransactionIncumbent,
  restartAfterSnapshotFailure,
  restoreAfterRejectedCandidate,
  stopTransactionIncumbent
} from './roand-transaction-incumbent'
import { withRoandLogTail } from '../install/roand-remote-log-tail'
import { roandCandidateLaunchFailureCode } from '../../roand/diagnostics/roand-host-unavailable'
import { errorMessage } from '../../../shared/errors/error-message'

type Outcome = Extract<RoandDeployResult, { outcome: 'installed-not-activated' }>

export const ROAND_ACTIVATION_POLICY_REFUSED_CODE = 'roand_activation_policy_refused'

export async function activateInstalledRoand(
  options: RoandDeployOptions & { localRoandDir: string },
  fullVersion: string,
  remoteDir: string,
  lock: RoandActivationLockControl
): Promise<RoandDeployResult> {
  const now = options.now ?? ((): Date => new Date())
  const notActivated = (
    code: string,
    reason: string,
    extra: { startCheckFailed?: true; forceable?: true } = {}
  ): Outcome => ({ outcome: 'installed-not-activated', fullVersion, code, reason, ...extra })
  const deferred = (defer: Extract<RoandUpdatePlan, { action: 'defer' }>): Outcome =>
    notActivated(defer.code, defer.reason, defer.forceable ? { forceable: true } : {})
  const record = await readRoandActivationRecord(options)
  const planFor = roandUpdatePlanner(record, fullVersion, options.force)
  const census = censusForLockedRecord(options, record)
  let plan = planFor(census)
  if (plan.action === 'noop') {
    return { outcome: 'already-active', fullVersion }
  }
  const refusal = options.admitRecord?.(record, fullVersion)
  if (refusal) {
    return notActivated(ROAND_ACTIVATION_POLICY_REFUSED_CODE, refusal)
  }
  // Read the candidate's identity before any stop: a bundle without the Node launcher
  // (e.g. a standalone Bun build) must refuse here, while the incumbent still serves.
  let candidateBuildHash: string
  try {
    candidateBuildHash = computeLocalRoandBuildHash(options.localRoandDir)
  } catch (error) {
    return notActivated(
      'roand_candidate_identity_unreadable',
      `The ${fullVersion} bundle at ${options.localRoandDir} has no readable launcher to prove ` +
        `which build a launch serves: ${errorMessage(error)} Nothing was stopped.`,
      { startCheckFailed: true }
    )
  }
  const asksCandidate = asksCandidateForLiveDaemons(census, options.force)
  if (plan.action === 'defer' && !awaitsCandidateDaemonProbe(census, plan, asksCandidate)) {
    return deferred(plan)
  }
  const preflight = await preflightRoandCandidate(
    { ...options, remoteInstallDir: remoteDir, fullVersion },
    asksCandidate
  )
  if ('failure' in preflight) {
    return notActivated(preflight.code, preflight.failure, { startCheckFailed: true })
  }
  const { hostDaemonProtocols } = preflight
  plan = planFor(census, hostDaemonProtocols)
  if (plan.action === 'defer') {
    return deferred(plan)
  }

  // Proven not running and unstartable (#52171): it is never relaunched here, so its hash is not needed.
  let leaveStopped = census.incumbentStopped === true
  let incumbent: RoandSlotIdentity | null = null
  if (record.active) {
    const resolved = await resolveTransactionIncumbent(options, record.active, leaveStopped)
    if ('unverified' in resolved) {
      return notActivated(
        'roand_incumbent_identity_unverifiable',
        `The active roand ${record.active} build identity could not be verified before ` +
          `stopping it: ${resolved.unverified} Nothing was stopped.`
      )
    }
    incumbent = resolved
  } else {
    const admission = parseInitialRoandActivationAdmission(
      await execRoandRemoteOr(
        options,
        initialRoandActivationAdmissionCommand(
          options.host,
          options.userDataDir,
          remoteDir,
          options.nodePath
        )
      )
    )
    if (admission.decision === 'defer') {
      return notActivated(admission.code, admission.reason)
    }
  }

  // Scan snapshot room before recount so slow scans cannot outdate stop admission.
  const roomless = await roandSnapshotRoomRefusal(options, record, fullVersion)
  if (roomless) {
    return notActivated(ROAND_SNAPSHOT_SPACE_INSUFFICIENT_CODE, roomless)
  }

  const startedAt = now()
  let transaction: RoandActivateTransaction = createRoandActivationTransaction({
    transactionId: randomUUID(),
    candidateVersion: fullVersion,
    appVersion: options.appVersion,
    recordBefore: record,
    snapshotDirName: roandSnapshotDirName(fullVersion, startedAt.getTime()),
    now: startedAt
  })
  const beginMutating = (): void => {
    lock.retainOnError()
    // After mutation starts, cancellation would strand a stopped host; finish or roll back.
    options = withoutAbortSignal(options)
  }
  if (incumbent) {
    // Recount immediately before stop; the initial census may predate a long upload.
    const fenced = await runFencedStop({
      recountCensus: () =>
        countedLockedRecord(options, record)
          ? options.recountCensus()
          : Promise.reject(new Error('not the incumbent this update counted')),
      releaseIncumbentAdmission: options.releaseIncumbentAdmission,
      now: () => now().getTime(),
      refuse: (recounted) => {
        const plan =
          recountLostInProcessCount(census, recounted) ?? planFor(recounted, hostDaemonProtocols)
        return plan.action === 'defer' ? deferred(plan) : null
      },
      prepare: () => writeRoandActivationTransaction(options, transaction),
      stale: () =>
        notActivated(
          'roand_update_terminal_census_unavailable',
          'The terminal count went stale before the current server could be stopped, so nothing ' +
            'was stopped. ROAN IDE will try the update again.'
        ),
      stop: () => {
        beginMutating()
        // A stop that signalled a live process proves the incumbent was serving after all.
        return stopTransactionIncumbent(
          options,
          incumbent,
          lock,
          () => {
            leaveStopped = false
          },
          remoteDir
        )
      },
      stopMayHaveBeenSent: (unstopped) => unstopped === null || unstopped.stopMayBeUnderway
    })
    if ('refused' in fenced) {
      return fenced.refused
    }
    if (fenced.stopped) {
      return notActivated(
        'roand_outgoing_stop_incomplete',
        `${fenced.stopped.reason} No snapshot was taken and the candidate was not started. ROAN IDE ` +
          'requires matching runtime readiness before signaling an incumbent and confirmed exit ' +
          'before snapshotting.'
      )
    }
  } else {
    await writeRoandActivationTransaction(options, transaction)
    beginMutating()
  }
  transaction = withRoandActivationIncumbentStopped(transaction, now())
  await writeRoandActivationTransaction(options, transaction)

  const captured = await captureRoandActivationSnapshot(options, transaction, record)
  if (captured.state === 'failed') {
    const { reason } = captured
    const restarted = incumbent
      ? ` The incumbent was stopped before snapshotting; ${await restartAfterSnapshotFailure(options, incumbent, lock, leaveStopped)}`
      : ''
    throw new Error(
      `Could not snapshot ${options.userDataDir} before activating ${fullVersion}` +
        `${reason ? `: ${reason}` : ''}. ROAN IDE's persisted state carries no schema version, so ` +
        'without a snapshot a rollback has no way back. Refusing to activate. Fix what stops ' +
        `the copy (often a full disk or quota on ${roandRemoteBaseDir(options.host, options.remoteHome)}), ` +
        `then reconnect.${restarted}`
    )
  }
  const { snapshot } = captured
  transaction = withRoandActivationSnapshot(transaction, captured.state, now())
  await writeRoandActivationTransaction(options, transaction)

  const { verdict, launchError } = await launchAndJudgeRoandSlot(options, {
    remoteInstallDir: remoteDir,
    fullVersion,
    buildHash: candidateBuildHash
  })
  if (verdict.decision === 'reject') {
    const [code, reason] =
      launchError === undefined
        ? [verdict.code, verdict.reason]
        : [
            roandCandidateLaunchFailureCode(launchError),
            `The candidate failed while starting: ${errorMessage(launchError)}`
          ]
    const restored = await restoreAfterRejectedCandidate(options, lock, {
      launchedDir: roandSlotDir(options, transaction.candidateVersion),
      launchedVersion: transaction.candidateVersion,
      transactionStartedAt: transaction.startedAt,
      incumbent,
      restoreState: transaction.snapshot,
      leaveIncumbentStopped: leaveStopped
    })
    const located =
      `${reason} Candidate stderr is at ` +
      `${joinRemotePath(options.host, remoteDir, ROAND_LOG_FILENAME)}. ${restored}`
    return notActivated(code, await withRoandLogTail(options, remoteDir, located), {
      startCheckFailed: true
    })
  }

  const recordAfter = withActivatedVersion(record, fullVersion, snapshot, now(), options.appVersion)
  transaction = withRoandActivationCandidateReady(transaction, recordAfter, now())
  await writeRoandActivationTransaction(options, transaction)
  await writeRoandActivationRecord(options, recordAfter)
  return { outcome: 'installed-and-activated', fullVersion, verdict }
}
