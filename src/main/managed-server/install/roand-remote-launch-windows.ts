// Win32-OpenSSH kills session jobs; require native breakaway without WMI/PowerShell, then record PID plus creation time.
import {
  ROAND_WINDOWS_BREAKAWAY_CONTRACT,
  parseWindowsBreakawayLaunchReport,
  WINDOWS_BREAKAWAY_ENV_FLAG,
  WINDOWS_BREAKAWAY_LAUNCH_FLAG,
  WINDOWS_BREAKAWAY_PROCESS_FILE_FLAG,
  WINDOWS_BREAKAWAY_STDERR_FLAG,
  WINDOWS_BREAKAWAY_STDERR_KEEP_PREVIOUS_FLAG,
  WINDOWS_BREAKAWAY_STDOUT_FLAG
} from '../../../shared/remote-runtime/roand-lifecycle/windows-breakaway-launch'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'
import {
  roandWindowsNodeCommandLine,
  roandWindowsSlotOpCommand,
  readRoandWindowsEncodedAnswer
} from './roand-remote-windows-node'
import {
  ROAND_WINDOWS_ENTRY_MARKER,
  ROAND_WINDOWS_RUNTIME_MARKER
} from '../host-state/roand-windows-host-script'
import {
  ROAND_LOG_FILENAME,
  ROAND_READINESS_FILENAME,
  ROAND_WINDOWS_PROCESS_FILENAME
} from './roand-remote-host-support'
import { roandManagedLaunchEnv, type RoandLaunchSpec } from './roand-remote-launch'
import { ROAND_WINDOWS_LAUNCH_REFUSED_CODE } from '../../roand/diagnostics/roand-host-unavailable'

export class RoandWindowsLaunchRefusedError extends Error {
  readonly code = ROAND_WINDOWS_LAUNCH_REFUSED_CODE
  constructor(reason: string) {
    super(
      `The Windows host refused to start roand outside the SSH session (${reason}). roand needs ` +
        'a job that allows breakaway and a slot with the process-tree launcher; it never falls ' +
        'back to WMI.'
    )
    this.name = 'RoandWindowsLaunchRefusedError'
  }
}

/** The launcher reported that it could not start roand. */
export class RoandWindowsLaunchFailedError extends Error {
  constructor(detail: string) {
    super(`roand's Windows launcher did not start the candidate: ${detail}.`)
    this.name = 'RoandWindowsLaunchFailedError'
  }
}

/** Resolve pinned slot runtime and remove stale instance-stop intent before launch. */
export function windowsRoandLaunchRuntimeCommand(
  host: RemoteHostPlatform,
  slotDir: string
): string {
  return roandWindowsSlotOpCommand(host, slotDir, 'slot-runtime', [slotDir, 'clear-stop-request'])
}

export function readWindowsRoandSlotRuntime(output: string): string {
  const runtime = readRoandWindowsEncodedAnswer(output, ROAND_WINDOWS_RUNTIME_MARKER)
  if (!runtime) {
    throw new Error('The Windows host did not name the runtime this roand slot needs.')
  }
  return runtime
}

/** Older host scripts omit entry, implying the legacy single-file launcher. */
export function readWindowsRoandSlotEntry(
  output: string,
  host: RemoteHostPlatform,
  slotDir: string
): string {
  return (
    readRoandWindowsEncodedAnswer(output, ROAND_WINDOWS_ENTRY_MARKER) ??
    joinRemotePath(host, slotDir, 'roand.js')
  )
}

export function windowsRoandLaunchCommand(
  host: RemoteHostPlatform,
  spec: RoandLaunchSpec,
  slotRuntime: string,
  slotEntry = joinRemotePath(host, spec.remoteInstallDir, 'roand.js')
): string {
  const dir = spec.remoteInstallDir
  return roandWindowsNodeCommandLine(slotRuntime, [
    ...(slotEntry ? [slotEntry] : []),
    WINDOWS_BREAKAWAY_LAUNCH_FLAG,
    // CREATE_ALWAYS removes stale readiness before the launcher returns.
    WINDOWS_BREAKAWAY_STDOUT_FLAG,
    joinRemotePath(host, dir, ROAND_READINESS_FILENAME),
    WINDOWS_BREAKAWAY_STDERR_FLAG,
    joinRemotePath(host, dir, ROAND_LOG_FILENAME),
    // Preserve previous stderr for crash diagnosis across restart.
    WINDOWS_BREAKAWAY_STDERR_KEEP_PREVIOUS_FLAG,
    WINDOWS_BREAKAWAY_PROCESS_FILE_FLAG,
    joinRemotePath(host, dir, ROAND_WINDOWS_PROCESS_FILENAME),
    WINDOWS_BREAKAWAY_ENV_FLAG,
    `ROAN_VERSION=${spec.fullVersion}`,
    WINDOWS_BREAKAWAY_ENV_FLAG,
    `ROAN_USER_DATA=${spec.userDataDir}`,
    ...roandManagedLaunchEnv(spec).flatMap(([name, value]) => [
      WINDOWS_BREAKAWAY_ENV_FLAG,
      `${name}=${value}`
    ]),
    ROAND_WINDOWS_BREAKAWAY_CONTRACT.argsFlag,
    '--json',
    '--bind',
    spec.bindHost,
    '--port',
    String(spec.port)
  ])
}

export function hasWindowsRoandLaunchReport(output: string): boolean {
  return parseWindowsBreakawayLaunchReport(ROAND_WINDOWS_BREAKAWAY_CONTRACT, output) !== null
}

/** Return launched PID or surface native-breakaway refusal/failure. */
export function readWindowsRoandLaunchReport(output: string): number {
  const report = parseWindowsBreakawayLaunchReport(ROAND_WINDOWS_BREAKAWAY_CONTRACT, output)
  if (report?.method === 'breakaway') {
    return report.pid
  }
  if (report?.method === 'unavailable') {
    throw new RoandWindowsLaunchRefusedError(
      report.step ? `${report.reason} at ${report.step}` : report.reason
    )
  }
  if (report?.method === 'failed') {
    throw new RoandWindowsLaunchFailedError(
      `${report.reason}${report.step ? ` at ${report.step}` : ''} (code ${String(report.code ?? 0)})`
    )
  }
  throw new Error("roand's Windows launcher did not start the candidate: no launch report.")
}
