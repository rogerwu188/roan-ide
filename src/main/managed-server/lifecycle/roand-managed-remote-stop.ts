// Readiness and instance-lock records must agree before the slot's own build requests a stop.
import { randomUUID } from 'node:crypto'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import {
  selectRoandSlotEntryCommand,
  selectRoandSlotRuntimeCommand
} from '../install/roand-remote-runtime'
import { readWindowsRoandSlotEntry } from '../install/roand-remote-launch-windows'
import {
  parseRoandReadinessWaitOutput,
  readRoandReadinessNowCommand
} from '../install/roand-remote-readiness-wait'
import { execRoandRemote } from '../install/roand-remote-runtime-control'
import { readBoundedRoandRemoteRecord } from '../install/roand-remote-record-file'
import { roandSlotDir, type RoandSlotOptions } from '../activation/roand-recovery-slot'
import { isWindowsRemoteHost, joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'
import {
  roandWindowsNodeCommandLine,
  roandWindowsSlotOpCommand,
  readRoandWindowsEncodedAnswer
} from '../install/roand-remote-windows-node'
import { ROAND_WINDOWS_RUNTIME_MARKER } from '../host-state/roand-windows-host-script'
import { ROAND_LOCK_FILE_NAME } from '../../roand/instance-lock/roand-instance-lock'
import { parseRoandInstanceLockRecord } from '../../roand/instance-lock/roand-instance-lock-record'
import {
  ROAND_CANCEL_MANAGED_STOP_FLAG,
  ROAND_COMPLETE_MANAGED_STOP_FLAG,
  ROAND_MANAGED_STOP_REQUEST_FILE_FLAG,
  ROAND_STOP_REQUESTS_CAPABILITY,
  RoandManagedStopCancellationSchema,
  RoandManagedStopCompletionSchema,
  type RoandManagedStopCancellation,
  type RoandManagedStopCompletion,
  type RoandManagedStopContext,
  type RoandManagedStopRequest
} from '../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'

const LOCK_RECORD_MAX_BYTES = 64 * 1024

export class RoandManagedStopDispatchExpiredError extends Error {
  constructor() {
    super('The admission fence went stale before the stop could be sent. Roand keeps serving.')
  }
}

export function createRoandManagedStopRequest(
  context: RoandManagedStopContext,
  transactionId: string,
  admissionDeadline?: number
): RoandManagedStopRequest {
  const request = { ...context, transactionId, retireIdleDaemon: true as const }
  return admissionDeadline === undefined
    ? { ...request, schemaVersion: 1 }
    : { ...request, schemaVersion: 2, admissionDeadline }
}

export type RoandManagedStopTarget =
  | { state: 'ready'; context: RoandManagedStopContext; fencedManagedStop: boolean }
  | { state: 'refused'; verdict: 'unverifiable'; code: string; reason: string }

function refused(code: string, reason: string): RoandManagedStopTarget {
  return { state: 'refused', verdict: 'unverifiable', code, reason }
}

export async function readRemoteRoandManagedStopTarget(
  options: RoandSlotOptions,
  version: string
): Promise<RoandManagedStopTarget> {
  const slotDir = roandSlotDir(options, version)
  const readiness = parseRoandReadinessWaitOutput(
    options.host,
    await execRoandRemote(options, readRoandReadinessNowCommand(options.host, slotDir))
  )
  if (readiness.state !== 'ready' || !readiness.readiness.health) {
    return refused(
      'roand_managed_stop_readiness_unverifiable',
      `roand ${version} has no readable readiness record, so the running instance is unknown.`
    )
  }
  const { health, runtimeId } = readiness.readiness
  if (health.stopRequests !== ROAND_STOP_REQUESTS_CAPABILITY) {
    return refused(
      'roand_managed_stop_unsupported',
      `roand ${version} predates managed stop requests; it can only be stopped by signal.`
    )
  }
  const lockPath = joinRemotePath(options.host, options.userDataDir, ROAND_LOCK_FILE_NAME)
  const lockRead = await readBoundedRoandRemoteRecord(options, lockPath, LOCK_RECORD_MAX_BYTES)
  const lock = lockRead.state === 'present' ? parseRoandInstanceLockRecord(lockRead.raw) : null
  if (!lock || lock.pid !== health.pid || !runtimeId) {
    return refused(
      'roand_managed_stop_instance_unverifiable',
      `The instance lock does not name the roand ${version} that published readiness.`
    )
  }
  return {
    state: 'ready',
    fencedManagedStop: health.fencedManagedStop === true,
    context: {
      version,
      runtimeId,
      instance: {
        pid: lock.pid,
        startedAtMs: lock.startedAtMs,
        // Newer slots use boot/start ticks to avoid wall-clock drift; older readers drop them.
        ...(lock.linuxStartTicks && lock.bootId
          ? { linuxStartTicks: lock.linuxStartTicks, bootId: lock.bootId }
          : {}),
        nonce: lock.nonce,
        lockPath
      }
    }
  }
}

export async function completeRemoteRoandManagedStop(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest,
  stillFenced?: () => boolean
): Promise<RoandManagedStopCompletion> {
  const beforeDispatch =
    stillFenced &&
    (() => {
      if (!stillFenced()) {
        throw new RoandManagedStopDispatchExpiredError()
      }
    })
  return RoandManagedStopCompletionSchema.parse(
    await runSlotCommand(options, request, ROAND_COMPLETE_MANAGED_STOP_FLAG, beforeDispatch)
  )
}

export async function cancelRemoteRoandManagedStop(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest
): Promise<RoandManagedStopCancellation> {
  return RoandManagedStopCancellationSchema.parse(
    await runSlotCommand(options, request, ROAND_CANCEL_MANAGED_STOP_FLAG)
  )
}

// The slot's own build owns its stop-request format.
async function runSlotCommand(
  options: RoandSlotOptions,
  request: RoandManagedStopRequest,
  flag: string,
  beforeDispatch?: () => void
): Promise<unknown> {
  const slotDir = roandSlotDir(options, request.version)
  const output = isWindowsRemoteHost(options.host)
    ? await runWindowsSlotCommand(options, slotDir, request, flag, beforeDispatch)
    : await execRoandRemote(
        options,
        `${selectRoandSlotRuntimeCommand(options.host, slotDir, options.nodePath)} && ` +
          `${selectRoandSlotEntryCommand(options.host, slotDir)}; ` +
          `unset BUN_BE_BUN BUN_OPTIONS; ` +
          `"$roand_runtime" \${roand_entry:+"$roand_entry"} ${flag} ${quotePosixShell(JSON.stringify(request))}`,
        options.signal,
        beforeDispatch
      )
  const line = output
    .trim()
    .split('\n')
    .findLast((candidate) => candidate.trim().startsWith('{'))
  if (!line) {
    throw new Error('roand managed stop command returned no verifiable answer')
  }
  const parsed: unknown = JSON.parse(line)
  if (typeof parsed !== 'object' || parsed === null) {
    throw new Error('roand managed stop command returned no verifiable answer')
  }
  if (!('transactionId' in parsed) || parsed.transactionId !== request.transactionId) {
    throw new Error('roand managed stop command answered another transaction')
  }
  if (
    request.schemaVersion === 2 &&
    (!('schemaVersion' in parsed) ||
      parsed.schemaVersion !== 2 ||
      !('admissionDeadline' in parsed) ||
      parsed.admissionDeadline !== request.admissionDeadline)
  ) {
    throw new Error('roand managed stop command did not confirm the admission deadline')
  }
  if (
    request.schemaVersion === 2 &&
    flag === ROAND_CANCEL_MANAGED_STOP_FLAG &&
    (!('outcome' in parsed) || (parsed.outcome !== 'canceled' && parsed.outcome !== 'dispatched'))
  ) {
    throw new Error('roand managed stop command did not confirm the stop decision')
  }
  return parsed
}

// Stage JSON on Windows to avoid two command-line quoting layers.
async function runWindowsSlotCommand(
  options: RoandSlotOptions,
  slotDir: string,
  request: RoandManagedStopRequest,
  flag: string,
  beforeDispatch?: () => void
): Promise<string> {
  const slotAnswer = await execRoandRemote(
    options,
    roandWindowsSlotOpCommand(options.host, slotDir, 'slot-runtime', [slotDir])
  )
  const runtime = readRoandWindowsEncodedAnswer(slotAnswer, ROAND_WINDOWS_RUNTIME_MARKER)
  if (!runtime) {
    throw new Error('The Windows host did not name the runtime this roand slot needs.')
  }
  const entry = readWindowsRoandSlotEntry(slotAnswer, options.host, slotDir)
  const staged = joinRemotePath(options.host, slotDir, `.roand-stop-command-${randomUUID()}.json`)
  let removeStaged = true
  try {
    await options.conn.writeFile(staged, JSON.stringify(request), {
      hostPlatform: options.host,
      signal: options.signal
    })
    return await execRoandRemote(
      options,
      roandWindowsNodeCommandLine(runtime, [
        ...(entry ? [entry] : []),
        flag,
        ROAND_MANAGED_STOP_REQUEST_FILE_FLAG,
        staged
      ]),
      options.signal,
      beforeDispatch
    )
  } catch (error) {
    // Unconfirmed commands may still be reading the staged request.
    removeStaged = !isUnconfirmedSshCommandTermination(error)
    throw error
  } finally {
    if (removeStaged) {
      await execRoandRemote(
        options,
        roandWindowsSlotOpCommand(options.host, slotDir, 'remove-file', [staged])
      ).catch(() => {})
    }
  }
}
