/** Unchanged state makes restoring the snapshot a no-op, so rollback is one atomic record write. Any doubt keeps record and snapshot. */
import { execRoandRemote } from '../install/roand-remote-runtime-control'
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import {
  compareRoandStateSnapshotCommand,
  roandSnapshotIsUnchanged
} from '../host-state/roand-state-snapshot'
import { ROAND_RECOVERY_CHANGED_STATE_CODE } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { errorMessage } from '../../../shared/errors/error-message'
import { withRoandActivationLock } from './roand-activation-lock'
import { withRolledBackVersion, type RoandActivationRecord } from './roand-activation-record'
import {
  readRoandActivationRecordStrict,
  writeRoandActivationRecord
} from './roand-activation-record-store'
import { readRoandActivationTransaction } from './roand-activation-transaction-store'
import {
  initialRoandActivationAdmissionCommand,
  parseInitialRoandActivationAdmission
} from './roand-initial-activation-admission'
import { roandSnapshotPath } from './roand-incumbent-recovery'
import type { RoandSlotOptions } from './roand-recovery-slot'

export type RoandUnchangedStateRollback =
  | { outcome: 'rolled-back'; record: RoandActivationRecord }
  /** `retry` marks a refusal another run or a later boot may clear by itself. */
  | { outcome: 'refused'; code: string; retry: boolean; reason: string }

export async function rollBackUnchangedRoandActivation(
  options: RoandSlotOptions,
  input: {
    /** The unusable active slot; a record that moved on is not this caller's to roll back. */
    activeVersion: string
    /** Proves the exact predecessor and names a slot dir whose runtime can run the owner probe. */
    provePredecessor: (
      record: RoandActivationRecord
    ) => Promise<{ runtimeDir: string } | { refusal: string }>
    now?: () => Date
  }
): Promise<RoandUnchangedStateRollback> {
  const refuse = (code: string, reason: string, retry = false): RoandUnchangedStateRollback => ({
    outcome: 'refused',
    code,
    retry,
    reason
  })
  try {
    return await withRoandActivationLock<RoandUnchangedStateRollback>(
      options,
      async () => {
        if (await readRoandActivationTransaction(options)) {
          return refuse(
            'roand_boot_rollback_transaction_pending',
            'An interrupted activation must be reconciled first.',
            true
          )
        }
        const record = await readRoandActivationRecordStrict(options)
        if (record.active !== input.activeVersion) {
          return refuse(
            'roand_boot_rollback_record_changed',
            'Another run changed the activation record.',
            true
          )
        }
        if (!record.snapshot) {
          return refuse(
            'roand_boot_rollback_snapshot_missing',
            'The activation record names no pre-activation snapshot.'
          )
        }
        const predecessor = await input.provePredecessor(record)
        if ('refusal' in predecessor) {
          return refuse('roand_boot_rollback_no_safe_predecessor', predecessor.refusal)
        }
        const owner = parseInitialRoandActivationAdmission(
          await execRoandRemote(
            options,
            initialRoandActivationAdmissionCommand(
              options.host,
              options.userDataDir,
              predecessor.runtimeDir,
              options.nodePath
            )
          )
        )
        if (owner.decision !== 'proceed') {
          return refuse(owner.code, owner.reason, true)
        }
        const snapshotDir = roandSnapshotPath(options, record.snapshot.dirName)
        const comparison = await execRoandRemote(
          options,
          compareRoandStateSnapshotCommand(
            options.host,
            options.userDataDir,
            snapshotDir,
            roandRemoteBaseDir(options.host, options.remoteHome)
          )
        ).catch(() => '')
        if (!roandSnapshotIsUnchanged(comparison)) {
          return refuse(
            ROAND_RECOVERY_CHANGED_STATE_CODE,
            `Profile state changed since the snapshot at ${snapshotDir} (or the comparison ` +
              'could not be made), so the previous build was not started against it. The ' +
              'snapshot is retained.'
          )
        }
        const rolledBack = withRolledBackVersion(record, (input.now ?? (() => new Date()))())
        await writeRoandActivationRecord(options, rolledBack)
        return { outcome: 'rolled-back', record: rolledBack }
      },
      () =>
        refuse('roand_boot_rollback_fence_held', 'Another run holds the activation fence.', true)
    )
  } catch (error) {
    return refuse(
      'roand_boot_rollback_unverifiable',
      `The rollback preconditions could not be verified: ${errorMessage(error)}`
    )
  }
}
