// Wait on-host in one bounded exec; repeated SSH polling spawned process bursts and triggered Windows EDR.
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'
import {
  ROAND_PID_FILENAME,
  ROAND_PID_MACHINE_FILENAME,
  ROAND_READINESS_FILENAME,
  ROAND_READINESS_MAX_BYTES,
  ROAND_LAUNCH_MACHINE_COMMAND,
  POSIX_NO_SUCH_PROCESS_CASE
} from './roand-remote-host-support'
import {
  parseRoandReadinessOutput,
  readRoandReadinessCommand,
  type RoandReadinessParse
} from './roand-remote-launch'
import {
  roandWindowsSlotOpCommand,
  readRoandWindowsEncodedAnswer
} from './roand-remote-windows-node'
import { ROAND_WINDOWS_READINESS_MARKER } from '../host-state/roand-windows-host-script'

// Stay below the 30-second exec timeout so waits can answer before channel expiry.
export const ROAND_READINESS_WAIT_MAX_SECONDS = 20

const ROAND_LAUNCH_EXITED_MARKER = 'ROAND_LAUNCH_EXITED'

function posixReadinessWaitCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string,
  waitSeconds: number
): string {
  const file = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_READINESS_FILENAME))
  const read = `head -c ${ROAND_READINESS_MAX_BYTES + 1} ${file} 2>/dev/null`
  const pidFile = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_PID_FILENAME))
  const pidMachine = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_PID_MACHINE_FILENAME)
  )
  return [
    // Fail early only on proven exit from the launching machine; shared homes and unverified PIDs must keep waiting.
    `roand_launch_here() { roand_recorded=$(cat ${pidMachine} 2>/dev/null) && [ -n "$roand_recorded" ] && [ "$roand_recorded" = "$(${ROAND_LAUNCH_MACHINE_COMMAND} 2>/dev/null)" ]; };`,
    `roand_launch_exited() { roand_launch_here || return 1; pid=$(cat ${pidFile} 2>/dev/null); case "$pid" in "" | *[!0-9]*) return 1;; esac;`,
    `probe_error=$(LC_ALL=C kill -0 "$pid" 2>&1) || { case "$probe_error" in ${POSIX_NO_SUCH_PROCESS_CASE}) return 0;; esac; return 1; };`,
    // A zombie has exited too. /proc first (minimal distros ship no ps, #65477); ps on macOS. State follows the last ") ".
    'if roand_launch_stat=$(cat "/proc/$pid/stat" 2>/dev/null); then roand_launch_stat=${roand_launch_stat##*") "};',
    'else roand_launch_stat=$(ps -o stat= -p "$pid" 2>/dev/null) || roand_launch_stat=; fi;',
    'case "$roand_launch_stat" in Z*) return 0;; esac; return 1; };',
    // Probe fractional sleep once; POSIX hosts may support only integer seconds.
    'if sleep 0.05 2>/dev/null; then roand_readiness_wait_step=0.05; roand_readiness_full_every=5;',
    'else roand_readiness_wait_step=1; roand_readiness_full_every=1; fi;',
    // Bound elapsed time, not iterations: slow filesystem reads otherwise overrun the client exec deadline.
    `roand_readiness_wait_end=$(($(date +%s) + ${waitSeconds})); roand_readiness_polls=0;`,
    // Between full checks (every 0.25 s) only a builtin test watches for the file, so polling spawns nothing.
    `while :; do if [ -s ${file} ] || [ $((roand_readiness_polls % roand_readiness_full_every)) -eq 0 ]; then`,
    '[ "$(date +%s)" -lt "$roand_readiness_wait_end" ] || break;',
    `[ "$(${read} | wc -l)" -gt 0 ] && break;`,
    `[ "$(${read} | wc -c)" -gt ${ROAND_READINESS_MAX_BYTES} ] && break;`,
    `roand_launch_exited && { echo ${ROAND_LAUNCH_EXITED_MARKER}; break; };`,
    'fi; roand_readiness_polls=$((roand_readiness_polls + 1)); sleep "$roand_readiness_wait_step"; done;',
    `${read} || true`
  ].join(' ')
}

export function roandReadinessWaitCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string,
  waitSeconds: number
): string {
  const seconds = Math.max(0, Math.min(ROAND_READINESS_WAIT_MAX_SECONDS, Math.ceil(waitSeconds)))
  if (!isWindowsRemoteHost(host)) {
    return posixReadinessWaitCommand(host, remoteInstallDir, seconds)
  }
  return roandWindowsSlotOpCommand(host, remoteInstallDir, 'readiness-wait', [
    joinRemotePath(host, remoteInstallDir, ROAND_READINESS_FILENAME),
    String(ROAND_READINESS_MAX_BYTES),
    String(seconds)
  ])
}

export function parseRoandReadinessWaitOutput(
  host: RemoteHostPlatform,
  output: string
): RoandReadinessParse {
  return parseRoandReadinessOutput(
    isWindowsRemoteHost(host)
      ? (readRoandWindowsEncodedAnswer(output, ROAND_WINDOWS_READINESS_MARKER) ?? '')
      : withoutLaunchExitedMarker(output)
  )
}

export function roandLaunchExitedDuringWait(host: RemoteHostPlatform, output: string): boolean {
  return !isWindowsRemoteHost(host) && output.startsWith(`${ROAND_LAUNCH_EXITED_MARKER}\n`)
}

function withoutLaunchExitedMarker(output: string): string {
  return output.startsWith(`${ROAND_LAUNCH_EXITED_MARKER}\n`)
    ? output.slice(ROAND_LAUNCH_EXITED_MARKER.length + 1)
    : output
}

export function readRoandReadinessNowCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string
): string {
  // Windows host wait with zero delay substitutes for the unavailable head command.
  return isWindowsRemoteHost(host)
    ? roandReadinessWaitCommand(host, remoteInstallDir, 0)
    : readRoandReadinessCommand(host, remoteInstallDir)
}
