// Journal instance-bound stop under the activation fence; refuse live/unknown terminal census and deactivate only after proven exit.
import { randomUUID } from 'node:crypto'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import {
  readRoandActivationRecord,
  writeRoandActivationRecord
} from '../activation/roand-activation-record-store'
import { sameRoandActivationRecord } from '../activation/roand-activation-transaction'
import { writeRoandActivationTransaction } from '../activation/roand-activation-transaction-store'
import { withRoandActivationLock } from '../activation/roand-activation-lock'
import { roandActivationFenceRefusal } from '../activation/roand-activation-fence-hold'
import { runFencedStop } from '../activation/roand-fenced-stop'
import {
  committedRoandDecommissionRecord,
  createRoandDecommissionTransaction,
  withRoandDecommissionProcessExited,
  withRoandDecommissionStopDispatched
} from '../lifecycle/roand-decommission-transaction'
import {
  createRoandManagedStopRequest,
  readRemoteRoandManagedStopTarget
} from '../lifecycle/roand-managed-remote-stop'
import { settleRoandDecommissionStop } from '../lifecycle/roand-decommission-stop'
import type { RoandSlotOptions } from '../activation/roand-recovery-slot'
import type { RoandDecommissionResult } from '../../../shared/remote-runtime/roand-lifecycle/roand-decommission'
import {
  describeRoandLiveWork,
  ROAND_UPDATE_ADMISSION_FENCE_MS,
  type RoandTerminalCensus
} from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import type { RoandTerminalCensusRequestOptions } from '../lifecycle/roand-terminal-census-client'

type RoandDecommissionOptions = RoandSlotOptions & {
  /** Refuse if the host record changed since caller review. */
  record: RoandActivationRecord
  /** Fresh census must prove no live or uncounted terminals. */
  census: RoandTerminalCensus
  fencedCensus?: (options: RoandTerminalCensusRequestOptions) => Promise<RoandTerminalCensus>
  now?: () => Date
}

type Refusal = Extract<RoandDecommissionResult, { outcome: 'refused' }>

function refuse(verdict: Refusal['verdict'], code: string, reason: string): Refusal {
  return { outcome: 'refused', verdict, code, reason }
}

function censusRefusal(census: RoandTerminalCensus): Refusal | null {
  if (census.liveSessions === null) {
    return refuse(
      'unverifiable',
      'roand_decommission_census_unavailable',
      'The terminal daemon did not answer a session count, so decommissioning could end ' +
        'running work. Retry when the host answers.'
    )
  }
  if (census.liveSessions > 0) {
    return refuse(
      'live',
      'roand_decommission_terminals_running',
      `This host still has ${describeRoandLiveWork(census.liveSessions, census.liveRelays)}. ` +
        'Close them before decommissioning the server.'
    )
  }
  return null
}

export async function decommissionRemoteRoand(
  options: RoandDecommissionOptions
): Promise<RoandDecommissionResult> {
  const now = options.now ?? ((): Date => new Date())
  return withRoandActivationLock(
    options,
    async (lock) => {
      const record = await readRoandActivationRecord(options)
      if (!sameRoandActivationRecord(record, options.record)) {
        return refuse(
          'unverifiable',
          'roand_decommission_record_changed',
          'The host activation record changed since it was reviewed. Refresh and try again.'
        )
      }
      const activeVersion = record.active
      if (!activeVersion) {
        return refuse(
          'unverifiable',
          'roand_decommission_nothing_active',
          'No roand version is active on this host, so there is nothing to decommission.'
        )
      }
      const census = censusRefusal(options.census)
      if (census) {
        return census
      }
      const target = await readRemoteRoandManagedStopTarget(options, activeVersion)
      if (target.state === 'refused') {
        return refuse(target.verdict, target.code, target.reason)
      }

      let transaction = createRoandDecommissionTransaction({
        transactionId: randomUUID(),
        recordBefore: { ...record, active: activeVersion },
        now: now()
      })
      const prepared = transaction
      const prepare = () => writeRoandActivationTransaction(options, prepared)
      const stale = (): Refusal =>
        refuse(
          'unverifiable',
          'roand_decommission_census_stale',
          'The terminal count may have gone stale before stopping the server. Retry when ready.'
        )
      const dispatch = async (admissionDeadline?: number, stillFenced?: () => boolean) => {
        lock.retainOnError()
        const stopRequest = createRoandManagedStopRequest(
          target.context,
          transaction.transactionId,
          admissionDeadline
        )
        // Persist the exact request before the command may deliver it.
        transaction = withRoandDecommissionStopDispatched(prepared, stopRequest, now())
        await writeRoandActivationTransaction(options, transaction)
        if (stillFenced && !stillFenced()) {
          await prepare()
          return { state: 'stale' as const }
        }
        return settleRoandDecommissionStop(options, stopRequest, stillFenced)
      }
      let settlement: Awaited<ReturnType<typeof dispatch>>
      const count = options.fencedCensus
      if (target.fencedManagedStop && count) {
        const fenced = await runFencedStop({
          admissionFenceId: transaction.transactionId,
          recountCensus: (admissionFenceId) =>
            count({ admissionFenceId, closeAdmissionForMs: ROAND_UPDATE_ADMISSION_FENCE_MS }),
          releaseIncumbentAdmission: async (admissionFenceId) => {
            await count({ admissionFenceId, closeAdmissionForMs: 0 })
          },
          now: () => now().getTime(),
          refuse: (recount) => censusRefusal(recount) ?? fencedCensusRefusal(recount),
          prepare,
          stale,
          stop: (stillFenced, deadline) => dispatch(deadline, stillFenced),
          stopMayHaveBeenSent: (result) => result.state === 'unsettled' || result.state === 'exited'
        })
        if ('refused' in fenced) {
          return fenced.refused
        }
        settlement = fenced.stopped
      } else {
        await prepare()
        settlement = await dispatch()
      }
      if (settlement.state === 'stale') {
        return stale()
      }
      if (settlement.state === 'withdrawn') {
        return refuse(settlement.verdict, 'roand_decommission_stop_withdrawn', settlement.reason)
      }
      if (settlement.state === 'unsettled') {
        lock.retain()
        return refuse(settlement.verdict, 'roand_decommission_stop_unsettled', settlement.reason)
      }
      transaction = withRoandDecommissionProcessExited(transaction, now())
      await writeRoandActivationTransaction(options, transaction)
      await writeRoandActivationRecord(options, committedRoandDecommissionRecord(transaction))
      return {
        outcome: 'decommissioned',
        version: activeVersion,
        retirement: settlement.retirement
      }
    },
    async () => {
      const refusal = await roandActivationFenceRefusal(options, 'stop')
      return refuse('unverifiable', refusal.code, refusal.reason)
    }
  )
}

function fencedCensusRefusal(census: RoandTerminalCensus): Refusal | null {
  if (!census.admissionClosedUntil || census.chatSessions == null) {
    return refuse(
      'unverifiable',
      'roand_decommission_census_unavailable',
      'The server could not fence new launches and count live work. Retry when the host answers.'
    )
  }
  if (census.chatSessions > 0) {
    return refuse(
      'live',
      'roand_decommission_chats_running',
      'Chats are still running on this host. Close them before decommissioning the server.'
    )
  }
  return null
}
