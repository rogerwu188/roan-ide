import {
  roandActivationTransactionPath,
  parseRoandActivationTransaction,
  serializeRoandActivationTransaction,
  type RoandActivationTransaction
} from './roand-activation-transaction'
import {
  readBoundedRoandRemoteRecord,
  writeAtomicRoandRemoteRecord
} from '../install/roand-remote-record-file'
import type { RoandRemoteExecTarget } from '../install/roand-remote-runtime-control'
import { currentRoandFence } from './roand-activation-fence-scope'

const ROAND_ACTIVATION_TRANSACTION_MAX_BYTES = 64 * 1024

type RoandActivationTransactionStoreOptions = RoandRemoteExecTarget & { remoteHome: string }

/** Only verified absence returns null; unreadable journals retain the fence. */
export async function readRoandActivationTransaction(
  options: RoandActivationTransactionStoreOptions
): Promise<RoandActivationTransaction | null> {
  const read = await readBoundedRoandRemoteRecord(
    options,
    roandActivationTransactionPath(options.host, options.remoteHome),
    ROAND_ACTIVATION_TRANSACTION_MAX_BYTES
  )
  const parsed = parseRoandActivationTransaction(read.state === 'present' ? read.raw : null)
  if (parsed.state === 'unreadable') {
    throw new Error(`Cannot read this host's roand activation transaction: ${parsed.reason}`)
  }
  return parsed.state === 'ok' ? parsed.transaction : null
}

/** Stamp each write with its fence generation so release cannot delete another holder's journal. */
export function writeRoandActivationTransaction(
  options: RoandActivationTransactionStoreOptions,
  transaction: RoandActivationTransaction
): Promise<void> {
  const fenceToken = currentRoandFence()?.token
  return writeAtomicRoandRemoteRecord(
    options,
    roandActivationTransactionPath(options.host, options.remoteHome),
    serializeRoandActivationTransaction(fenceToken ? { ...transaction, fenceToken } : transaction)
  )
}
