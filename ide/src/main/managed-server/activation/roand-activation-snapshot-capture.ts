/** Capture runs only after the incumbent's confirmed exit: a live SQLite WAL is not a backup boundary. */
import { execRoandStateMutationOr } from '../host-state/roand-state-mutation-exec'
import { roandSnapshotsRoot } from '../host-state/roand-snapshot-room'
import {
  captureRoandStateSnapshotCommand,
  parseRoandSnapshotCapture
} from '../host-state/roand-state-snapshot'
import { roandSnapshotFailureReason } from '../host-state/roand-state-snapshot-space'
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import type { RoandActivationRecord, RoandStateSnapshot } from './roand-activation-record'
import type { RoandActivateTransaction } from './roand-activation-transaction'
import { roandSnapshotPath } from './roand-incumbent-recovery'
import type { RoandSlotOptions } from './roand-recovery-slot'

export type RoandActivationSnapshotCapture =
  | { state: 'captured' | 'empty'; snapshot: RoandStateSnapshot | null }
  | { state: 'failed'; reason: string | null }

export async function captureRoandActivationSnapshot(
  options: RoandSlotOptions,
  transaction: Pick<RoandActivateTransaction, 'snapshot' | 'candidateVersion' | 'startedAt'>,
  recordBefore: RoandActivationRecord
): Promise<RoandActivationSnapshotCapture> {
  const { dirName } = transaction.snapshot
  const output = await execRoandStateMutationOr(
    options,
    captureRoandStateSnapshotCommand(
      options.host,
      options.userDataDir,
      roandSnapshotPath(options, dirName),
      roandRemoteBaseDir(options.host, options.remoteHome),
      {
        snapshotsRoot: roandSnapshotsRoot(options),
        keep: [dirName, ...(recordBefore.snapshot ? [recordBefore.snapshot.dirName] : [])]
      }
    ),
    'FAILED'
  )
  const state = parseRoandSnapshotCapture(output)
  if (state === 'failed') {
    return { state, reason: roandSnapshotFailureReason(output) }
  }
  return {
    state,
    snapshot:
      state === 'captured'
        ? {
            dirName,
            takenBeforeVersion: transaction.candidateVersion,
            readableByVersion: recordBefore.active,
            takenAt: transaction.startedAt
          }
        : null
  }
}
