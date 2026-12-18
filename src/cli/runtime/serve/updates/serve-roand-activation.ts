/** Cuts a supervised server over to a staged build under the activation journal, so any interruption ends on one proven slot. */
import { randomUUID } from 'node:crypto'
import type { ChildProcess } from 'node:child_process'
import type { ProcessSpec } from '@roan/process-host/process-spec'
import { errorMessage } from '../../../../shared/errors/error-message'
import { ROAND_STARTUP_READINESS_TIMEOUT_MS } from '../../../../shared/remote-runtime/roand-distribution/roand-profile-preflight'
import type { ServeRoanAppArgs } from '../../../../shared/remote-runtime/serve-supervisor/roand-serve-argv'
import type { RoandHostTransport } from '../../../../main/managed-server/install/roand-host-transport'
import {
  captureRoandActivationSnapshot,
  computeRemoteInstallDir,
  createRoandActivationTransaction,
  ROAND_INSTALL_MODEL,
  roandSnapshotDirName,
  readRoandActivationRecordStrict,
  readRoandCandidateProcess,
  resolveRoandActivationReadinessTimeout,
  withRoandActivationCandidateProcess,
  withRoandActivationIncumbentStopped,
  withRoandActivationLock,
  withRoandActivationSnapshot,
  writeRoandActivationTransaction
} from '../../../../main/managed-server/roand-serve-update-runtime'
import type { RemoteHostPlatform } from '../../../../main/ssh/remote-host/ssh-remote-platform'
import { roandServeProcessSpec } from '../startup/serve-roand-launch'
import { supervisedStopSignal } from '../supervision/serve-supervised-stop'
import {
  launchForegroundCandidate,
  type CandidateSupervisionHandoff
} from './serve-roand-candidate-launch'
import {
  commitActivatedRoandSlot,
  resolveCutoverIncumbent,
  settleUnactivatedRoandCandidate
} from './serve-roand-cutover-settlement'
import {
  claimPendingRoandActivationIntent,
  consumePendingRoandActivationIntent,
  refusePendingRoandActivationIntent,
  type ServeChildExit
} from './serve-roand-pending-intent'
import { resolveRoandSlotRuntime } from './serve-roand-pinned-runtime'
import {
  rememberSupervisorFenceTokens,
  reserveSupervisedProfileState,
  supervisedRoandSlotOptions
} from './serve-roand-recovery-options'

/** A committed candidate that is still running, for ordinary supervision to adopt. */
export type RunningRoandCandidate = {
  spec: ProcessSpec
  child: ChildProcess
  handoff: CandidateSupervisionHandoff
}

export type SupervisedRoandCutoverResult =
  | { kind: 'none' }
  /** `running` is null when the child ended during the commit: boot the committed slot. */
  | { kind: 'activated'; running: RunningRoandCandidate | null }
  /** State is proven as the incumbent left it: start the incumbent again. */
  | { kind: 'rolled-back' }
  | { kind: 'interrupted' }
  /** Fence, journal and snapshot are retained; nothing may be started against this profile. */
  | { kind: 'fenced'; reason: string }
  /** The journal decides at the next boot selection. */
  | { kind: 'unresolved'; reason: string }

export async function executeSupervisedRoandCutover(options: {
  appRoot: string
  userDataPath: string
  args: ServeRoanAppArgs
  baseEnv: NodeJS.ProcessEnv
  webClientRoot?: string
  speechRecognizerDir?: string
  /** How the server that may have requested the cutover ended. */
  exit: ServeChildExit
  conn: RoandHostTransport
  host: RemoteHostPlatform
  spawnChild: (spec: ProcessSpec) => ChildProcess
  readinessTimeoutMs?: number
  log?: (line: string) => void
}): Promise<SupervisedRoandCutoverResult> {
  const { userDataPath } = options
  const isStopped = (): boolean => supervisedStopSignal().aborted
  const claimed = await claimPendingRoandActivationIntent({
    userDataPath,
    exit: options.exit,
    isStopped
  })
  if (claimed.kind !== 'intent') {
    return claimed
  }
  const { intent } = claimed
  const { candidateVersion } = intent
  const log = options.log ?? ((line: string) => process.stderr.write(`${line}\n`))
  const slotOpts = supervisedRoandSlotOptions(options)
  rememberSupervisorFenceTokens(userDataPath)

  let running: RunningRoandCandidate | null = null
  let reservation: ReturnType<typeof reserveSupervisedProfileState> | undefined
  const unreserve = (): void => void reservation?.release()
  const activated = (): SupervisedRoandCutoverResult => ({ kind: 'activated', running })
  try {
    return await withRoandActivationLock<SupervisedRoandCutoverResult>(
      slotOpts,
      async (lock) => {
        const refuse = async (why: string): Promise<SupervisedRoandCutoverResult> => {
          await refusePendingRoandActivationIntent(userDataPath, intent, why)
          return { kind: 'rolled-back' }
        }
        const recordBefore = await readRoandActivationRecordStrict(slotOpts)
        const candidateDir = computeRemoteInstallDir(
          ROAND_INSTALL_MODEL,
          userDataPath,
          candidateVersion
        )
        const runtime = await resolveRoandSlotRuntime(options, candidateDir)
        if (!runtime) {
          return refuse(`candidate slot ${candidateVersion} is missing its runtime executable.`)
        }
        // Without a provable way back the incumbent is restarted rather than replaced.
        let resolved
        try {
          resolved = await resolveCutoverIncumbent({
            appRoot: options.appRoot,
            fromVersion: intent.fromVersion,
            recordBefore,
            slotOpts
          })
        } catch (error) {
          return refuse(`the build to return to could not be identified: ${errorMessage(error)}`)
        }
        const { incumbent, previousBase, effectiveRecordBefore } = resolved
        if (isStopped()) {
          await refuse('the server was stopped before the cutover.')
          return { kind: 'interrupted' }
        }

        const startedAt = new Date()
        let transaction = withRoandActivationIncumbentStopped(
          createRoandActivationTransaction({
            transactionId: randomUUID(),
            candidateVersion,
            appVersion: intent.candidateAppVersion,
            recordBefore,
            snapshotDirName: roandSnapshotDirName(candidateVersion, startedAt.getTime()),
            now: startedAt
          }),
          startedAt
        )
        // One write at a time, and settlement waits for the last: a late write must not outlive the fence.
        let journaling = Promise.resolve()
        const journal = (next: typeof transaction): Promise<void> => {
          transaction = next
          journaling = journaling.then(() => writeRoandActivationTransaction(slotOpts, next))
          return journaling
        }
        await journal(transaction)
        lock.retainOnError()
        await consumePendingRoandActivationIntent(userDataPath)

        // The identity write of a candidate that already ended must land before settlement drains the journal.
        let arming: Promise<void> | undefined
        const settle = async (
          why: string,
          launched: boolean,
          restoredResult: SupervisedRoandCutoverResult
        ): Promise<SupervisedRoandCutoverResult> => {
          await arming?.catch(() => undefined)
          await journaling.catch(() => undefined)
          unreserve()
          const settled = await settleUnactivatedRoandCandidate({
            slotOpts,
            userDataPath,
            intent,
            transaction,
            incumbent,
            launched,
            lock,
            why
          })
          log(`[serve] Server update to ${intent.candidateAppVersion} was not applied: ${why}`)
          return settled.restored ? restoredResult : { kind: 'fenced', reason: settled.reason }
        }
        const rolledBack: SupervisedRoandCutoverResult = { kind: 'rolled-back' }

        if (isStopped()) {
          return settle('the server was stopped before the cutover.', false, {
            kind: 'interrupted'
          })
        }
        // No other server is admitted from the snapshot until the candidate holds the profile lock.
        try {
          reservation = reserveSupervisedProfileState(userDataPath)
        } catch (error) {
          return settle(`the profile is in use: ${errorMessage(error)}`, false, rolledBack)
        }
        const captured = await captureRoandActivationSnapshot(
          slotOpts,
          transaction,
          effectiveRecordBefore
        )
        if (captured.state === 'failed') {
          const detail = captured.reason ? `: ${captured.reason}` : ''
          return settle(`profile state could not be snapshotted${detail}.`, false, rolledBack)
        }
        await journal(withRoandActivationSnapshot(transaction, captured.state, new Date()))
        if (isStopped()) {
          return settle('the server was stopped during the cutover.', false, {
            kind: 'interrupted'
          })
        }

        const spec = roandServeProcessSpec(
          {
            kind: 'roand',
            runtime: runtime.runtime,
            // Node slots boot through the launcher (digest-verified); standalone Bun slots run their embedded server directly.
            entry: runtime.launcherEntry,
            version: candidateVersion
          },
          options.args,
          userDataPath,
          options.baseEnv,
          options.webClientRoot,
          options.speechRecognizerDir,
          undefined,
          { candidateTransactionId: transaction.transactionId }
        )
        log(
          `[serve] Starting candidate server ${intent.candidateAppVersion} (${candidateVersion}).`
        )
        let commit: Promise<void> | undefined
        const judged = await launchForegroundCandidate({
          spec,
          transactionId: transaction.transactionId,
          spawnChild: options.spawnChild,
          expected: { buildHash: intent.buildHash, fullVersion: candidateVersion },
          timeoutMs: resolveRoandActivationReadinessTimeout(
            options.readinessTimeoutMs,
            ROAND_STARTUP_READINESS_TIMEOUT_MS
          ),
          // Journaled before the child may take the profile, so recovery can stop exactly this process.
          beforeArm: (child) =>
            (arming = (async () => {
              const candidateProcess =
                child.pid === undefined ? null : await readRoandCandidateProcess(child.pid)
              if (!candidateProcess) {
                throw new Error('the candidate process could not be identified.')
              }
              await journal(
                withRoandActivationCandidateProcess(transaction, candidateProcess, new Date())
              )
              reservation?.releaseOnceOwnedBy(candidateProcess)
            })()),
          commit: () =>
            (commit = journaling.then(() =>
              commitActivatedRoandSlot({
                slotOpts,
                userDataPath,
                intent,
                recordBefore: effectiveRecordBefore,
                snapshot: captured.snapshot,
                transaction,
                previousBase
              })
            ))
        })
        if (judged.outcome === 'activated') {
          running = { spec, child: judged.child, handoff: judged.handoff }
          log(`[serve] Activated server ${intent.candidateAppVersion} (${candidateVersion}).`)
          return activated()
        }
        if (commit) {
          // Once a commit write began, only the journal can say which slot owns the profile.
          const committed = await commit.then(
            () => true,
            () => false
          )
          if (committed) {
            return isStopped() ? { kind: 'interrupted' } : activated()
          }
          lock.retain()
          return {
            kind: 'unresolved',
            reason: `The commit of server ${candidateVersion} did not finish; the activation journal decides at the next start.`
          }
        }
        return judged.outcome === 'rejected'
          ? settle(judged.reason, true, rolledBack)
          : settle('the server was stopped during the cutover.', true, { kind: 'interrupted' })
      },
      () => ({ kind: 'unresolved', reason: 'Another run holds the activation fence.' })
    )
  } catch (error) {
    // A committed, running candidate stays adopted even if releasing its fence failed.
    if (running) {
      return activated()
    }
    const reason = `The cutover to server ${candidateVersion} stopped early: ${errorMessage(error)}`
    log(`[serve] ${reason}`)
    return { kind: 'unresolved', reason }
  } finally {
    unreserve()
  }
}
