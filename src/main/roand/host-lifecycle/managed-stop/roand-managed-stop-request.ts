import { createHash } from 'node:crypto'
import { lstatSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { readNodeFileSyncWithinLimit } from '../../../../shared/file-content/node-bounded-file-reader'
import {
  ROAND_MANAGED_STOP_REQUEST_MAX_BYTES,
  ROAND_MANAGED_STOP_REQUEST_PREFIX,
  RoandManagedStopRequestSchema,
  type RoandManagedStopContext,
  type RoandManagedStopInstance,
  type RoandManagedStopRequest
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import {
  readRoandInstanceLockRecord,
  type RoandLockRecord
} from '../../instance-lock/roand-instance-lock-record'

/** Nonce-scoped paths prevent requests from addressing a previous instance. */
export function roandManagedStopRequestPath(instance: RoandManagedStopInstance): string {
  const digest = createHash('sha256').update(instance.nonce).digest('hex')
  return join(dirname(instance.lockPath), `${ROAND_MANAGED_STOP_REQUEST_PREFIX}.${digest}`)
}

export function readRoandManagedStopRequest(path: string): RoandManagedStopRequest {
  if (!lstatSync(path).isFile()) {
    throw new Error('roand_managed_stop_request_not_regular_file')
  }
  const { buffer } = readNodeFileSyncWithinLimit(path, ROAND_MANAGED_STOP_REQUEST_MAX_BYTES)
  return RoandManagedStopRequestSchema.parse(JSON.parse(buffer.toString('utf8')))
}

function sameRoandManagedStopInstance(
  left: RoandManagedStopInstance,
  right: Pick<RoandManagedStopInstance, 'pid' | 'startedAtMs' | 'nonce'>
): boolean {
  return (
    left.pid === right.pid && left.startedAtMs === right.startedAtMs && left.nonce === right.nonce
  )
}

export function roandInstanceLockNames(instance: RoandManagedStopInstance): boolean {
  return readRoandInstanceLockNaming(instance) !== null
}

export function readRoandInstanceLockNaming(
  instance: RoandManagedStopInstance
): RoandLockRecord | null {
  if (!lstatSync(instance.lockPath).isFile()) {
    return null
  }
  const record = readRoandInstanceLockRecord(instance.lockPath)
  return record !== null && sameRoandManagedStopInstance(instance, record) ? record : null
}

export function validateRoandManagedStopRequest(
  context: RoandManagedStopContext,
  requestPath: string
): RoandManagedStopRequest {
  const request = readRoandManagedStopRequest(requestPath)
  if (
    request.version !== context.version ||
    request.runtimeId !== context.runtimeId ||
    // Windows clients and servers may use different separators for the same lock.
    resolve(request.instance.lockPath) !== resolve(context.instance.lockPath) ||
    !sameRoandManagedStopInstance(request.instance, context.instance)
  ) {
    throw new Error('roand_managed_stop_request_identity_mismatch')
  }
  if (!roandInstanceLockNames(context.instance)) {
    throw new Error('roand_managed_stop_instance_lock_changed')
  }
  return request
}
