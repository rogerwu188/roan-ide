// Redirect detached candidate stdout to its version directory so readiness does not hold SSH open.
import type { RoandLaunchEnvEntry } from './roand-host-transport'
import {
  ROAND_LAUNCHER_FILENAME,
  ROAND_SERVER_ENTRY_FILENAME
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { ROAND_STANDALONE_POSIX_EXECUTABLE } from '../../../shared/remote-runtime/roand-distribution/roand-standalone-executable'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  remoteBasename,
  remoteDirname,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'
import { RELAY_REMOTE_DIR } from './remote-install-root'
import { ROAND_WSL_HOST_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'
import {
  assertPosixRoandHost as assertPosixHost,
  ROAND_LOG_FILENAME,
  ROAND_PID_FILENAME,
  ROAND_LAUNCH_MACHINE_COMMAND,
  ROAND_PID_MACHINE_FILENAME,
  ROAND_READINESS_FILENAME,
  ROAND_READINESS_MAX_BYTES,
  posixProcessAliveShellFunction,
  posixProcessArgsShellFunction
} from './roand-remote-host-support'
import {
  posixSlotProcessScanShellFunction,
  writeRoandPidAtomicallyCommand
} from './roand-remote-pid-marker'
import type { ServeReadiness } from '../../server/serve-readiness'
import { selectRoandSlotRuntimeCommand } from './roand-remote-runtime'
import { ROAND_STOP_REQUEST_FILENAME } from '../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { roandWindowsSlotOpCommand } from './roand-remote-windows-node'
import {
  captureRoandLaunchSshSessionCommand,
  recordsRoandLaunchSshSession,
  writeRoandLaunchSshSessionCommand
} from './roand-launch-ssh-session'
import {
  ROAND_E2E_IDLE_TIMEOUT_ENV,
  readRoandE2EIdleTimeoutMs
} from '../../../shared/remote-runtime/roand-lifecycle/roand-idle-exit'
import { ROAND_MANAGED_ACTIVATION_ROOT_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-managed-launch-env'

export type RoandLaunchSpec = {
  remoteInstallDir: string
  nodePath: string
  fullVersion: string
  /** Shared across versions; rollback requires a snapshot. */
  userDataDir: string
  bindHost: string
  port: number
  /** Shared activation fence; managed SSH launches may idle out. */
  activationRoot: string
}

/** Older roand versions ignore these launch variables. */
export function roandManagedLaunchEnv(
  spec: RoandLaunchSpec,
  env: NodeJS.ProcessEnv = process.env
): [string, string][] {
  const e2eTimeout = readRoandE2EIdleTimeoutMs(env)
  return [
    [ROAND_MANAGED_ACTIVATION_ROOT_ENV, spec.activationRoot],
    ...(e2eTimeout === null
      ? []
      : [[ROAND_E2E_IDLE_TIMEOUT_ENV, String(e2eTimeout)] satisfies [string, string]])
  ]
}

/** WSL without systemd kills nohup children with wsl.exe --exec; use a separate session. */
export type RoandLaunchDetach = 'nohup' | 'setsid'

const ROAND_SETSID_PID_WAIT_TRIES = 100

/** Halving V8's 16 MB semi-spaces saves ~30 MB idle RSS; a CLI flag because the heap cannot be resized later. */
export const ROAND_RUNTIME_V8_FLAGS = '--max-semi-space-size=8'

/** Pass bind explicitly so launch policy cannot change with installed-version defaults. */
export function roandLaunchCommand(
  host: RemoteHostPlatform,
  spec: RoandLaunchSpec,
  detach: RoandLaunchDetach = 'nohup',
  hostEnv: readonly RoandLaunchEnvEntry[] = []
): string {
  assertPosixHost(host)
  const dir = quotePosixShell(spec.remoteInstallDir)
  // Relative artifact paths reduce command size; every use follows the same-shell cd.
  const readiness = quotePosixShell(ROAND_READINESS_FILENAME)
  const log = quotePosixShell(ROAND_LOG_FILENAME)
  // PID writes run outside nohup’s backgrounded cd; reuse one absolute path to stay within command budgets.
  const pidFile = '"$roand_pid"'
  // Liveness matches runtime argv against the absolute entry or standalone binary path.
  const entry = quotePosixShell(
    joinRemotePath(host, spec.remoteInstallDir, ROAND_LAUNCHER_FILENAME)
  )
  const standalone = quotePosixShell(
    joinRemotePath(host, spec.remoteInstallDir, ROAND_STANDALONE_POSIX_EXECUTABLE)
  )
  const baseDir = remoteDirname(spec.remoteInstallDir, host)
  // Tighten only the managed root, never an unrelated custom-slot parent.
  const privateDirs = [
    ...(remoteBasename(baseDir, host) === RELAY_REMOTE_DIR ? [baseDir] : []),
    spec.remoteInstallDir
  ]
  // Capture in the launching shell; detached subshell variables do not return here.
  const recordSession = detach === 'nohup' && recordsRoandLaunchSshSession(host)
  const launchEnv = [
    `ROAN_VERSION=${quotePosixShell(spec.fullVersion)}`,
    `ROAN_USER_DATA=${quotePosixShell(spec.userDataDir)}`,
    ...roandManagedLaunchEnv(spec).map(([name, value]) => `${name}=${quotePosixShell(value)}`)
  ]
  return [
    `roand_pid=${quotePosixShell(joinRemotePath(host, spec.remoteInstallDir, ROAND_PID_FILENAME))};`,
    // Record the launching machine before detaching; absent boot identity leaves it unverified.
    `{ ${ROAND_LAUNCH_MACHINE_COMMAND};}>"$roand_pid${ROAND_PID_MACHINE_FILENAME.slice(ROAND_PID_FILENAME.length)}" 2>/dev/null;`,
    ...(recordSession ? [captureRoandLaunchSshSessionCommand()] : []),
    // Preserve login umask for daemon children creating user files.
    'roand_login_umask=$(umask);',
    // Pairing-token artifacts need umask 077 from creation; semicolon also covers the external PID write.
    'umask 077;',
    // A failed write must not leave the previous run's PID to be judged instead (#51014). Not in the
    // && chain: nohup backgrounds that whole chain, where this would race the PID write below.
    `rm -f ${pidFile};`,
    // Tighten existing artifacts best-effort; umask cannot repair their modes.
    `{ chmod 700 ${privateDirs.map(quotePosixShell).join(' ')} 2>/dev/null || :; } &&`,
    `cd ${dir} &&`,
    `${selectRoandSlotRuntimeCommand(host, spec.remoteInstallDir, spec.nodePath)} &&`,
    `if [ -x ${standalone} ]; then roand_launch_entry=; roand_launch_v8_flags=; else roand_launch_entry=${entry}; roand_launch_v8_flags=${quotePosixShell(ROAND_RUNTIME_V8_FLAGS)}; fi &&`,
    // Truncate so relaunch cannot activate on the previous process’s readiness.
    `: > ${readiness} &&`,
    // Required: truncating redirects retain old file modes.
    `chmod 600 ${readiness} &&`,
    `{ chmod 600 ${pidFile} ${log} 2>/dev/null || :; } &&`,
    `rm -f ${quotePosixShell(ROAND_STOP_REQUEST_FILENAME)} &&`,
    ...(detach === 'setsid'
      ? setsidLaunchTail(spec, readiness, log, pidFile, launchEnv, hostEnv)
      : [
          // Open redirects under 077 before restoring daemon login umask.
          `{ umask "$roand_login_umask" && ${PRESERVE_STRIPPED_BUN_CA_POLICY_SH} && unset BUN_BE_BUN BUN_OPTIONS &&`,
          ...launchEnv,
          // exec keeps $! equal to runtime PID; in-place launcher loading also preserves older clients’ argv checks.
          'exec nohup "$roand_runtime" $roand_runtime_flags $roand_launch_v8_flags ${roand_launch_entry:+"$roand_launch_entry"}',
          `--json --bind ${quotePosixShell(spec.bindHost)} --port ${String(spec.port)};`,
          `} > ${readiness} 2>> ${log} < /dev/null &`,
          `${writeRoandPidAtomicallyCommand('$!', '$roand_pid')} &&`,
          ...(recordSession
            ? [`${writeRoandLaunchSshSessionCommand(host, spec.userDataDir)} &&`]
            : []),
          `cat ${pidFile}`
        ])
  ].join(' ')
}

// Any stripped BUN_OPTIONS sets the boolean skip signal without shell flag matching.
const PRESERVE_STRIPPED_BUN_CA_POLICY_SH =
  '{ [ -z "${BUN_OPTIONS:-}" ] || export ROAN_OS_CA_POLICY_SET=1; }'

/** setsid -f exits its parent, so the exec child records $$; BusyBox uses background setsid without -f. */
function setsidLaunchTail(
  spec: RoandLaunchSpec,
  readiness: string,
  log: string,
  pidFile: string,
  launchEnv: readonly string[],
  hostEnv: readonly RoandLaunchEnvEntry[]
): string[] {
  return [
    ...launchEnv,
    // Only WSL setsid launches receive this marker.
    `${ROAND_WSL_HOST_ENV}=1`,
    ...hostEnv.map(launchEnvAssignment),
    'sh -c \'roand_detach() { if setsid -f true >/dev/null 2>&1; then setsid -f "$@"; ' +
      'else setsid "$@" & fi; }; roand_detach "$@"\' roand-detach',
    `sh -c '${writeRoandPidAtomicallyCommand('$$', '$1')} && umask "$2" && shift 2 && ${PRESERVE_STRIPPED_BUN_CA_POLICY_SH} && unset BUN_BE_BUN BUN_OPTIONS && exec "$@"' roand-launch ${pidFile}`,
    '"$roand_login_umask"',
    '"$roand_runtime" $roand_runtime_flags $roand_launch_v8_flags ${roand_launch_entry:+"$roand_launch_entry"}',
    `--json --bind ${quotePosixShell(spec.bindHost)} --port ${String(spec.port)}`,
    `> ${readiness} 2>> ${log} < /dev/null &&`,
    `roand_wait=0; while [ ! -s ${pidFile} ] && [ "$roand_wait" -lt ${ROAND_SETSID_PID_WAIT_TRIES} ];`,
    'do sleep 0.05; roand_wait=$((roand_wait + 1)); done;',
    `cat ${pidFile}`
  ]
}

function launchEnvAssignment([name, value, mode]: RoandLaunchEnvEntry): string {
  if (mode !== 'keep-existing') {
    return `${assertEnvName(name)}=${quotePosixShell(value)}`
  }
  // Inside "${NAME:-default}" quotes are literal, so only quote-free defaults are expressible.
  if (!/^[A-Za-z0-9._=:,/-]+$/.test(value)) {
    throw new Error(`roand_launch_env_default_invalid:${name}`)
  }
  return `${assertEnvName(name)}="\${${name}:-${value}}"`
}

function assertEnvName(name: string): string {
  if (!/^[A-Z_][A-Z0-9_]*$/.test(name)) {
    throw new Error(`roand_launch_env_name_invalid:${name}`)
  }
  return name
}

export function readRoandReadinessCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string
): string {
  assertPosixHost(host)
  const readiness = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_READINESS_FILENAME)
  )
  return `head -c ${ROAND_READINESS_MAX_BYTES + 1} ${readiness} 2>/dev/null || true`
}

/** LIVE/DEAD/UNKNOWN distinguish proven state from missing/denied identity probes.
 * No PID or readiness file means NEVER_LAUNCHED, which also proves this slot has no process. */
export function roandLivenessProbeCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string
): string {
  if (isWindowsRemoteHost(host)) {
    return roandWindowsSlotOpCommand(host, remoteInstallDir, 'liveness', [remoteInstallDir])
  }
  const pidFile = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_PID_FILENAME))
  const readiness = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_READINESS_FILENAME)
  )
  const launcher = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_LAUNCHER_FILENAME))
  const server = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_SERVER_ENTRY_FILENAME)
  )
  const standalone = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_STANDALONE_POSIX_EXECUTABLE)
  )
  return [
    posixProcessAliveShellFunction({ refuseUnverifiable: true }),
    posixProcessArgsShellFunction(),
    // PID reuse needs argv identity; absent ps leaves conservative liveness checks to decide.
    `roand_launcher=${launcher}; roand_server=${server}; roand_standalone=${standalone};`,
    // The probe's own shell, or the shell wrapping it, carries the slot paths in its argv; after a
    // restart either can hold the old PID. A shell elsewhere may be an older launcher's live parent.
    // Match standalone server flag `--json` so BUN_BE_BUN child workers (detached daemon/CLI) never mimic server liveness.
    'roand_reused() { { [ "$1" = "$$" ] || [ "$1" = "$PPID" ]; } && return 0; ' +
      'args=$(roand_args "$1") && [ -n "$args" ] && ' +
      'case "$args" in *"$roand_launcher"* | *"$roand_server"* | *"$roand_standalone --json"*) return 1;; *) return 0;; esac; };',
    posixSlotProcessScanShellFunction(),
    `pid=$(cat ${pidFile} 2>/dev/null);`,
    'case "$pid" in',
    `"" ) if [ -e ${pidFile} ] || [ -e ${readiness} ]; then roand_unnamed; else echo ${ROAND_NEVER_LAUNCHED}; fi;;`,
    '*[!0-9]* ) roand_unnamed;;',
    '* ) if roand_reused "$pid"; then echo DEAD; elif roand_alive "$pid"; then echo LIVE; else echo DEAD; fi;;',
    'esac'
  ].join(' ')
}

export const ROAND_NEVER_LAUNCHED = 'NEVER_LAUNCHED'

export type RoandLiveness = 'LIVE' | 'DEAD' | 'UNKNOWN' | typeof ROAND_NEVER_LAUNCHED

export function parseRoandLiveness(output: string): RoandLiveness {
  const value = output.trim().split('\n').pop()?.trim()
  return value === 'LIVE' || value === 'DEAD' || value === ROAND_NEVER_LAUNCHED ? value : 'UNKNOWN'
}

/** Only DEAD/NEVER_LAUNCHED permit lifecycle changes; UNKNOWN proves nothing. */
export function roandLivenessProvenExited(liveness: RoandLiveness): boolean {
  return liveness === 'DEAD' || liveness === ROAND_NEVER_LAUNCHED
}

export function roandLivenessAnswerBlocksGc(output: string): boolean {
  return roandLivenessBlocksGc(parseRoandLiveness(output))
}

export function roandLivenessBlocksGc(liveness: RoandLiveness): boolean {
  return !roandLivenessProvenExited(liveness)
}

export type RoandReadinessParse =
  | { state: 'ready'; readiness: ServeReadiness }
  | { state: 'pending' }
  | { state: 'malformed'; reason: string }

/** Treat an unfinished last line as pending; polling can race a candidate stdout append. */
export function parseRoandReadinessOutput(raw: string): RoandReadinessParse {
  if (Buffer.byteLength(raw, 'utf8') > ROAND_READINESS_MAX_BYTES) {
    return { state: 'malformed', reason: 'readiness payload exceeds the 256 KiB limit' }
  }
  const lines = raw.split('\n')
  for (const [index, line] of lines.entries()) {
    const trimmed = line.trim()
    if (!trimmed.startsWith('{')) {
      continue
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(trimmed)
    } catch {
      // Only an unterminated last line can recover from a partial write.
      return index === lines.length - 1
        ? { state: 'pending' }
        : { state: 'malformed', reason: 'readiness line is not valid JSON' }
    }
    if (typeof parsed !== 'object' || parsed === null) {
      continue
    }
    const payload = parsed as { type?: unknown }
    if (payload.type !== 'roan_server_ready') {
      return {
        state: 'malformed',
        reason: `expected an roan_server_ready line, got type=${JSON.stringify(payload.type)}`
      }
    }
    return { state: 'ready', readiness: toServeReadiness(payload as Record<string, unknown>) }
  }
  return { state: 'pending' }
}

function toServeReadiness(payload: Record<string, unknown>): ServeReadiness {
  return {
    runtimeId: typeof payload.runtimeId === 'string' ? payload.runtimeId : '',
    boundEndpoint: typeof payload.boundEndpoint === 'string' ? payload.boundEndpoint : null,
    advertisedEndpoint:
      typeof payload.advertisedEndpoint === 'string' ? payload.advertisedEndpoint : null,
    managedWslCliReconciliation:
      payload.managedWslCliReconciliation === 'pending' ||
      payload.managedWslCliReconciliation === 'failed'
        ? payload.managedWslCliReconciliation
        : 'settled',
    pairing: payload.pairing as ServeReadiness['pairing'],
    ...(payload.health ? { health: payload.health as ServeReadiness['health'] } : {})
  }
}
