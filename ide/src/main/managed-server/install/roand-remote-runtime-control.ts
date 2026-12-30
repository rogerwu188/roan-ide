import { ROAND_STARTUP_READINESS_TIMEOUT_MS } from '../../../shared/remote-runtime/roand-distribution/roand-profile-preflight'
import {
  roandLaunchCommand,
  parseRoandReadinessOutput,
  type RoandLaunchSpec,
  type RoandReadinessParse
} from './roand-remote-launch'
import {
  hasWindowsRoandLaunchReport,
  readWindowsRoandLaunchReport,
  readWindowsRoandSlotRuntime,
  readWindowsRoandSlotEntry,
  windowsRoandLaunchCommand,
  windowsRoandLaunchRuntimeCommand
} from './roand-remote-launch-windows'
import {
  ROAND_READINESS_WAIT_MAX_SECONDS,
  roandLaunchExitedDuringWait,
  roandReadinessWaitCommand,
  parseRoandReadinessWaitOutput
} from './roand-remote-readiness-wait'
import type { RoandHostTransport } from './roand-host-transport'
import { errorMessage } from '../../../shared/errors/error-message'
import {
  execCommand,
  isSshCommandExitError,
  isUnconfirmedSshCommandTermination
} from '../../ssh/remote-exec/remote-exec-command'
import {
  currentRoandFence,
  isRoandFenceLost,
  RoandFenceLostError,
  posixRoandFenceGuard
} from '../activation/roand-activation-fence-scope'
import { roandWindowsHomeOpCommand } from './roand-remote-windows-node'
import { ROAND_WINDOWS_FENCE_ARG } from '../host-state/roand-windows-host-fence-ops'
import {
  isWindowsRemoteHost,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'

// Pause even after early host answers to avoid a tight retry loop.
const READINESS_RETRY_PAUSE_MS = 1_000

export type RoandRemoteExecTarget = {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  signal?: AbortSignal
  /** Locates the runtime store for host-record scripts; required on Windows, unused elsewhere. */
  remoteHome?: string
}

/** A held activation fence must still name this run before any host step. */
export async function execRoandRemote(
  target: RoandRemoteExecTarget,
  command: string,
  signal = target.signal,
  beforeDispatch?: () => void
): Promise<string> {
  const fence = currentRoandFence()
  const run = (line: string): Promise<string> =>
    execCommand(target.conn, line, {
      wrapCommand: target.host.commandDialect !== 'powershell',
      signal
    })
  try {
    if (!fence) {
      beforeDispatch?.()
      return await run(command)
    }
    if (!isWindowsRemoteHost(target.host)) {
      beforeDispatch?.()
      return await run(`${posixRoandFenceGuard(fence)} ${command}`)
    }
    // Host ops check ownership internally; other commands need a preceding check.
    if (!command.includes(ROAND_WINDOWS_FENCE_ARG) && target.remoteHome) {
      await run(roandWindowsHomeOpCommand(target.host, target.remoteHome, 'fence-check', []))
    }
    beforeDispatch?.()
    return await run(command)
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    throw isRoandFenceLost(error) ? new RoandFenceLostError() : error
  }
}

/** Only confirmed failures use fallback; unconfirmed failures and lost fences propagate. */
export function execRoandRemoteOr(
  target: RoandRemoteExecTarget,
  command: string,
  fallback = ''
): Promise<string> {
  return execRoandRemote(target, command).catch((error: unknown) => {
    if (isUnconfirmedSshCommandTermination(error) || error instanceof RoandFenceLostError) {
      throw error
    }
    return fallback
  })
}

/** Recovery paths must finish even when the request that started them was cancelled. */
export function withoutAbortSignal<T extends { signal?: AbortSignal }>(
  options: T
): Omit<T, 'signal'> {
  const { signal: _signal, ...rest } = options
  return rest
}

export async function launchRoandAndAwaitReadiness(
  target: RoandRemoteExecTarget & {
    readinessTimeoutMs?: number
    sleep?: (ms: number) => Promise<void>
  },
  spec: RoandLaunchSpec
): Promise<RoandReadinessParse> {
  if (isWindowsRemoteHost(target.host)) {
    const slotAnswer = await execRoandRemote(
      target,
      windowsRoandLaunchRuntimeCommand(target.host, spec.remoteInstallDir)
    )
    const slotRuntime = readWindowsRoandSlotRuntime(slotAnswer)
    const slotEntry = readWindowsRoandSlotEntry(slotAnswer, target.host, spec.remoteInstallDir)
    readWindowsRoandLaunchReport(
      await windowsLaunchReportOutput(
        target,
        windowsRoandLaunchCommand(target.host, spec, slotRuntime, slotEntry)
      )
    )
  } else {
    await execRoandRemote(
      target,
      roandLaunchCommand(
        target.host,
        spec,
        target.conn.roandLaunchDetach ?? 'nohup',
        (await target.conn.roandLaunchEnv?.({ fullVersion: spec.fullVersion })) ?? []
      )
    )
  }
  const deadline = Date.now() + (target.readinessTimeoutMs ?? ROAND_STARTUP_READINESS_TIMEOUT_MS)
  const sleep = target.sleep ?? ((ms: number) => new Promise((r) => setTimeout(r, ms)))
  let last = parseRoandReadinessOutput('')
  let lastWaitError: unknown
  // Always read once, even if client scheduling outlasted the deadline.
  for (let first = true; first || Date.now() < deadline; first = false) {
    target.signal?.throwIfAborted()
    const waitSeconds = Math.min(
      ROAND_READINESS_WAIT_MAX_SECONDS,
      Math.ceil((deadline - Date.now()) / 1000)
    )
    let output: string
    try {
      output = await execRoandRemote(
        target,
        roandReadinessWaitCommand(target.host, spec.remoteInstallDir, waitSeconds)
      )
    } catch (error) {
      if (
        (error instanceof Error && error.name === 'AbortError') ||
        isUnconfirmedSshCommandTermination(error) ||
        error instanceof RoandFenceLostError
      ) {
        throw error
      }
      // Failed reads do not prove launch failure; stopping here could kill a healthy candidate.
      lastWaitError = error
      console.warn(`[roand] readiness wait failed; retrying: ${errorMessage(error)}`)
      await sleep(READINESS_RETRY_PAUSE_MS)
      continue
    }
    target.signal?.throwIfAborted()
    lastWaitError = undefined
    last = parseRoandReadinessWaitOutput(target.host, output)
    // An exited launch answers as the deadline would, so callers attach the same log tail.
    if (last.state !== 'pending' || roandLaunchExitedDuringWait(target.host, output)) {
      return last
    }
    await sleep(READINESS_RETRY_PAUSE_MS)
  }
  if (lastWaitError !== undefined) {
    throw lastWaitError
  }
  return last
}

/** The launcher writes its report before exiting nonzero, so a failed launch still names its cause. */
async function windowsLaunchReportOutput(
  target: RoandRemoteExecTarget,
  command: string
): Promise<string> {
  try {
    return await execRoandRemote(target, command)
  } catch (error) {
    // Without a report the command error carries the better diagnostic.
    if (isSshCommandExitError(error) && hasWindowsRoandLaunchReport(error.stdout)) {
      return error.stdout
    }
    throw error
  }
}
