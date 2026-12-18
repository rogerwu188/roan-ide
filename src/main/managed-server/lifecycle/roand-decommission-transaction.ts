// Only process-exited may commit; dispatched phases nest under prepared for released readers.
import {
  serializeRoandActivationRecord,
  withDeactivatedVersion,
  withDeactivatedVersionCommitted,
  type RoandActivationRecord
} from '../activation/roand-activation-record'
import { ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION } from '../activation/roand-activation-transaction-schema'
import type { RoandManagedStopRequest } from '../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'

export type RoandDecommissionTransaction = {
  schemaVersion: typeof ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION
  transactionId: string
  operation: 'decommission'
  phase: 'prepared' | 'stop-dispatched' | 'process-exited'
  startedAt: string
  updatedAt: string
  activeVersion: string
  recordBefore: RoandActivationRecord
  recordAfter: RoandActivationRecord
  request: RoandManagedStopRequest | null
}

/** Released desktops drop this field. */
type RoandDecommissionDispatch = {
  phase: 'stop-dispatched' | 'process-exited'
  request: RoandManagedStopRequest
}

type RoandDecommissionJournal = Omit<RoandDecommissionTransaction, 'phase' | 'request'> & {
  phase: 'prepared'
  request: null
  dispatched?: RoandDecommissionDispatch
}

export type RoandDecommissionRecoveryPlan =
  | { action: 'confirm-decommissioned'; version: string; record: RoandActivationRecord | null }
  /** Completion or cancellation must settle a possibly delivered request. */
  | { action: 'resume-stop'; request: RoandManagedStopRequest; record: RoandActivationRecord }
  | { action: 'keep-serving'; version: string }

export function createRoandDecommissionTransaction(options: {
  transactionId: string
  recordBefore: RoandActivationRecord & { active: string }
  now: Date
}): RoandDecommissionTransaction {
  const timestamp = options.now.toISOString()
  return {
    schemaVersion: ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION,
    transactionId: options.transactionId,
    operation: 'decommission',
    phase: 'prepared',
    startedAt: timestamp,
    updatedAt: timestamp,
    activeVersion: options.recordBefore.active,
    recordBefore: options.recordBefore,
    recordAfter: withDeactivatedVersion(options.recordBefore),
    request: null
  }
}

export function withRoandDecommissionStopDispatched(
  transaction: RoandDecommissionTransaction,
  request: RoandManagedStopRequest,
  now: Date
): RoandDecommissionTransaction {
  return { ...transaction, phase: 'stop-dispatched', updatedAt: now.toISOString(), request }
}

export function withRoandDecommissionProcessExited(
  transaction: RoandDecommissionTransaction,
  now: Date
): RoandDecommissionTransaction {
  return { ...transaction, phase: 'process-exited', updatedAt: now.toISOString() }
}

/** Keep top-level prepared so released readers relaunch the recorded build instead of downgrading.
 * Their parser drops dispatched; their completed-stop path loses activeAppVersion protection. */
export function roandDecommissionJournal(
  transaction: RoandDecommissionTransaction
): RoandDecommissionJournal {
  const { phase, request, ...rest } = transaction
  return phase === 'prepared' || !request
    ? { ...rest, phase: 'prepared', request: null }
    : { ...rest, phase: 'prepared', request: null, dispatched: { phase, request } }
}

export function roandDecommissionTransactionDefect(
  transaction: RoandDecommissionTransaction
): string | null {
  if (transaction.recordBefore.active !== transaction.activeVersion) {
    return 'decommission version does not match recordBefore'
  }
  if (
    serializeRoandActivationRecord(transaction.recordAfter) !==
    serializeRoandActivationRecord(withDeactivatedVersion(transaction.recordBefore))
  ) {
    return 'recordAfter is not the deactivated recordBefore'
  }
  if (transaction.request && transaction.request.version !== transaction.activeVersion) {
    return 'stop request names another version'
  }
  return null
}

export function planRoandDecommissionRecovery(
  transaction: RoandDecommissionTransaction,
  committed: boolean
): RoandDecommissionRecoveryPlan {
  if (committed) {
    return { action: 'confirm-decommissioned', version: transaction.activeVersion, record: null }
  }
  if (transaction.phase === 'process-exited') {
    return {
      action: 'confirm-decommissioned',
      version: transaction.activeVersion,
      record: committedRoandDecommissionRecord(transaction)
    }
  }
  if (transaction.phase === 'stop-dispatched' && transaction.request) {
    return {
      action: 'resume-stop',
      request: transaction.request,
      record: committedRoandDecommissionRecord(transaction)
    }
  }
  return { action: 'keep-serving', version: transaction.activeVersion }
}

/** Preserve advisory fields alongside the journaled recordAfter. */
export function committedRoandDecommissionRecord(
  transaction: RoandDecommissionTransaction
): RoandActivationRecord {
  return withDeactivatedVersionCommitted(transaction.recordBefore)
}
