// Pre-stop census can go stale; only fenced idle-daemon retirement proves snapshot replacement safe.
import {
  readRemoteRoandManagedStopTarget,
  type RoandManagedStopTarget
} from './roand-managed-remote-stop'
import { settleRoandDecommissionStop } from './roand-decommission-stop'
import type { RoandSlotOptions } from '../activation/roand-recovery-slot'
import type { RoandManagedStopRequest } from '../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'

type RoandRollbackBarrier =
  | { state: 'retired' }
  | { state: 'withdrawn'; reason: string }
  /** Stop underway or unconfirmed; retain the fence. */
  | { state: 'unsettled'; reason: string }
  /** Exit without proof of idle terminals requires restarting the incumbent. */
  | { state: 'unproven'; reason: string }

export async function readRoandRollbackBarrierTarget(
  options: RoandSlotOptions,
  version: string
): Promise<RoandManagedStopTarget> {
  const target = await readRemoteRoandManagedStopTarget(options, version)
  return target.state === 'ready'
    ? target
    : {
        ...target,
        code: 'roand_rollback_terminal_barrier_unavailable',
        reason:
          `${target.reason} A rollback needs roand to prove no terminal runs at its stop; ` +
          'nothing was changed.'
      }
}

export async function stopIncumbentBehindTerminalBarrier(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest,
  stillFenced: () => boolean
): Promise<RoandRollbackBarrier> {
  const settlement = await settleRoandDecommissionStop(options, request, stillFenced)
  if (settlement.state === 'withdrawn' || settlement.state === 'unsettled') {
    return { state: settlement.state, reason: settlement.reason }
  }
  if (settlement.retirement === 'retired') {
    return { state: 'retired' }
  }
  return {
    state: 'unproven',
    reason:
      `roand ${request.version} stopped, but its terminal daemon reported ` +
      `${settlement.retirement} work at the stop, so the older snapshot was not restored.`
  }
}

type RoandRollbackBarrierRefusal = {
  outcome: 'refused' | 'failed'
  code: string
  reason: string
  retainFence: boolean
  restartIncumbent: boolean
}

/** Only retired daemons permit replacing current state with an older snapshot. */
export function rollbackBarrierRefusal(
  barrier: RoandRollbackBarrier
): RoandRollbackBarrierRefusal | null {
  switch (barrier.state) {
    case 'retired':
      return null
    case 'withdrawn':
      return {
        outcome: 'failed',
        code: 'roand_rollback_stop_withdrawn',
        reason: barrier.reason,
        retainFence: false,
        restartIncumbent: false
      }
    case 'unsettled':
      return {
        outcome: 'failed',
        code: 'roand_rollback_stop_incomplete',
        reason: `${barrier.reason} Nothing was restored.`,
        retainFence: true,
        restartIncumbent: false
      }
    case 'unproven':
      return {
        outcome: 'refused',
        code: 'roand_rollback_terminals_at_stop',
        reason: barrier.reason,
        retainFence: false,
        restartIncumbent: true
      }
  }
}
