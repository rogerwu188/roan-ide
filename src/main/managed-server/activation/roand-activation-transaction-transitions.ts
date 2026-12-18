import type { RoandActivationRecord } from './roand-activation-record'
import { ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION } from './roand-activation-transaction-schema'
import type { RoandCandidateProcess } from './roand-foreground-candidate-process'
import type {
  RoandActivateTransaction,
  RoandRollbackTransaction
} from './roand-activation-transaction'

export function createRoandActivationTransaction(options: {
  transactionId: string
  candidateVersion: string
  appVersion?: string
  recordBefore: RoandActivationRecord
  snapshotDirName: string
  now: Date
}): RoandActivateTransaction {
  const timestamp = options.now.toISOString()
  return {
    schemaVersion: ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION,
    transactionId: options.transactionId,
    operation: 'activate',
    phase: 'prepared',
    startedAt: timestamp,
    updatedAt: timestamp,
    candidateVersion: options.candidateVersion,
    candidateAppVersion: options.appVersion ?? null,
    recordBefore: options.recordBefore,
    recordAfter: null,
    snapshot: { dirName: options.snapshotDirName, state: 'pending' }
  }
}

export function withRoandActivationIncumbentStopped(
  transaction: RoandActivateTransaction,
  now: Date
): RoandActivateTransaction {
  return {
    ...transaction,
    phase: 'incumbent-stopped',
    updatedAt: now.toISOString()
  }
}

export function withRoandActivationSnapshot(
  transaction: RoandActivateTransaction,
  state: 'captured' | 'empty',
  now: Date
): RoandActivateTransaction {
  return {
    ...transaction,
    phase: 'snapshot-captured',
    updatedAt: now.toISOString(),
    snapshot: { dirName: transaction.snapshot.dirName, state }
  }
}

export function withRoandActivationCandidateProcess(
  transaction: RoandActivateTransaction,
  candidateProcess: RoandCandidateProcess,
  now: Date
): RoandActivateTransaction {
  return { ...transaction, updatedAt: now.toISOString(), candidateProcess }
}

export function withRoandActivationCandidateReady(
  transaction: RoandActivateTransaction,
  recordAfter: RoandActivationRecord,
  now: Date
): RoandActivateTransaction {
  return {
    ...transaction,
    phase: 'candidate-ready',
    updatedAt: now.toISOString(),
    recordAfter
  }
}

export function createRoandRollbackTransaction(options: {
  transactionId: string
  incumbentVersion: string
  targetVersion: string
  recordBefore: RoandActivationRecord
  recordAfter: RoandActivationRecord
  rescueDirName: string
  now: Date
}): RoandRollbackTransaction {
  const timestamp = options.now.toISOString()
  return {
    schemaVersion: ROAND_ACTIVATION_TRANSACTION_SCHEMA_VERSION,
    transactionId: options.transactionId,
    operation: 'rollback',
    phase: 'prepared',
    startedAt: timestamp,
    updatedAt: timestamp,
    incumbentVersion: options.incumbentVersion,
    targetVersion: options.targetVersion,
    recordBefore: options.recordBefore,
    recordAfter: options.recordAfter,
    rescue: { dirName: options.rescueDirName, state: 'pending' }
  }
}

export function withRoandRollbackPhase(
  { stopRequest: _stopRequest, ...transaction }: RoandRollbackTransaction,
  phase: 'incumbent-stopped' | 'rollback-state-restored' | 'target-ready',
  now: Date
): RoandRollbackTransaction {
  return { ...transaction, phase, updatedAt: now.toISOString() }
}

export function withRoandRollbackRescue(
  transaction: RoandRollbackTransaction,
  state: 'captured' | 'empty',
  now: Date
): RoandRollbackTransaction {
  return {
    ...transaction,
    phase: 'rescue-captured',
    updatedAt: now.toISOString(),
    rescue: { dirName: transaction.rescue.dirName, state }
  }
}
