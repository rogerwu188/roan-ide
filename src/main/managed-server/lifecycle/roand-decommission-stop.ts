// Lost stop answers are unverifiable; only confirmed exit or cancellation releases the fence.
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'
import {
  cancelRemoteRoandManagedStop,
  completeRemoteRoandManagedStop,
  RoandManagedStopDispatchExpiredError
} from './roand-managed-remote-stop'
import type { RoandSlotOptions } from '../activation/roand-recovery-slot'
import type {
  RoandDaemonRetirementVerdict,
  RoandManagedStopRequest
} from '../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { errorMessage } from '../../../shared/errors/error-message'

type RoandDecommissionStopSettlement =
  | { state: 'exited'; retirement: RoandDaemonRetirementVerdict }
  /** Confirmed cancellation leaves the incumbent serving. */
  | { state: 'withdrawn'; verdict: 'live' | 'unverifiable'; reason: string }
  /** Stop underway or unconfirmed; retain the fence. */
  | { state: 'unsettled'; verdict: 'live' | 'unverifiable'; reason: string }

export async function settleRoandDecommissionStop(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest,
  stillFenced?: () => boolean
): Promise<RoandDecommissionStopSettlement> {
  let verdict: 'live' | 'unverifiable'
  let reason: string
  try {
    const completion = await completeRemoteRoandManagedStop(options, request, stillFenced)
    if (completion.verdict === 'exited') {
      // A completion without a recorded outcome proves exit but not retirement.
      return { state: 'exited', retirement: completion.retirement ?? 'unverifiable' }
    }
    verdict = completion.verdict
    reason = `roand ${request.version} did not exit (${completion.verdict}).`
  } catch (error) {
    if (error instanceof RoandManagedStopDispatchExpiredError) {
      return { state: 'withdrawn', verdict: 'unverifiable', reason: error.message }
    }
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    verdict = 'unverifiable'
    reason = `The host gave no verifiable stop verdict: ${errorMessage(error)}`
  }
  try {
    const cancellation = await cancelRemoteRoandManagedStop(options, request)
    if (cancellation.outcome === 'canceled') {
      return {
        state: 'withdrawn',
        verdict,
        reason: `${reason} The stop request was withdrawn; roand keeps serving.`
      }
    }
    return {
      state: 'unsettled',
      verdict: 'live',
      reason: `${reason} roand already acted on the request and is still stopping.`
    }
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    return {
      state: 'unsettled',
      verdict: 'unverifiable',
      reason: `${reason} Withdrawing the request gave no verifiable answer: ${errorMessage(error)}`
    }
  }
}

/** Completion can publish. Recovery first arbitrates with the listener over an unclaimed intent. */
export async function recoverFencedRoandStop(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest
): Promise<RoandDecommissionStopSettlement> {
  const cancellation = await cancelRemoteRoandManagedStop(options, request)
  return cancellation.outcome === 'canceled'
    ? { state: 'withdrawn', verdict: 'live', reason: 'The unclaimed stop was withdrawn.' }
    : settleRoandDecommissionStop(options, request)
}
