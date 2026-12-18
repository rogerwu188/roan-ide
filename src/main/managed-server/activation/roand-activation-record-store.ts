// Unreadable activation records must fail closed; treating them as absent could overwrite a live install and its rollback target.
import type { RoandHostTransport } from '../install/roand-host-transport'
import { RELAY_REMOTE_DIR } from '../install/remote-install-root'
import {
  ROAND_ACTIVATION_FILENAME,
  emptyRoandActivationRecord,
  parseRoandActivationRecord,
  parseRoandActivationRecordStrict,
  serializeRoandActivationRecord,
  type RoandActivationReadResult,
  type RoandActivationRecord
} from './roand-activation-record'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'
import {
  readBoundedRoandRemoteRecord,
  writeAtomicRoandRemoteRecord
} from '../install/roand-remote-record-file'

const ROAND_ACTIVATION_RECORD_MAX_BYTES = 64 * 1024

type ActivationRecordTarget = {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  remoteHome: string
  signal?: AbortSignal
}

export function roandActivationPath(host: RemoteHostPlatform, remoteHome: string): string {
  return joinRemotePath(host, remoteHome, RELAY_REMOTE_DIR, ROAND_ACTIVATION_FILENAME)
}

async function readActivationRecordState(
  options: ActivationRecordTarget
): Promise<RoandActivationReadResult> {
  const read = await readBoundedRoandRemoteRecord(
    options,
    roandActivationPath(options.host, options.remoteHome),
    ROAND_ACTIVATION_RECORD_MAX_BYTES
  )
  return read.state === 'absent' ? read : parseRoandActivationRecord(read.raw)
}

export async function readRoandActivationRecord(
  options: ActivationRecordTarget
): Promise<RoandActivationRecord> {
  const parsed = await readActivationRecordState(options)
  if (parsed.state === 'ok') {
    return parsed.record
  }
  if (parsed.state === 'unreadable') {
    throw new Error(`Cannot read this host's roand activation record: ${parsed.reason}`)
  }
  return emptyRoandActivationRecord()
}

/** For a supervisor boot: only a missing file or an explicit null means nothing is active. */
export async function readRoandActivationRecordStrict(
  options: ActivationRecordTarget
): Promise<RoandActivationRecord> {
  const path = roandActivationPath(options.host, options.remoteHome)
  const read = await readBoundedRoandRemoteRecord(options, path, ROAND_ACTIVATION_RECORD_MAX_BYTES)
  if (read.state === 'absent') {
    return emptyRoandActivationRecord()
  }
  const parsed = parseRoandActivationRecordStrict(read.raw)
  if (parsed.state !== 'ok') {
    throw new Error(
      `The activation record at ${path} is malformed (${parsed.state === 'absent' ? 'empty' : parsed.reason}).`
    )
  }
  return parsed.record
}

/** Refuse replacement of unreadable records, including schemas written by newer clients. */
export async function writeRoandActivationRecord(
  options: ActivationRecordTarget,
  record: RoandActivationRecord
): Promise<void> {
  const existing = await readActivationRecordState(options)
  if (existing.state === 'unreadable') {
    throw new Error(`Refusing to overwrite this host's roand activation record: ${existing.reason}`)
  }
  await writeAtomicRoandRemoteRecord(
    options,
    roandActivationPath(options.host, options.remoteHome),
    serializeRoandActivationRecord(record)
  )
}
