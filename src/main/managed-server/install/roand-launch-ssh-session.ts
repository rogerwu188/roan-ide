/** macOS pins Local Network attribution at spawn: SSH-launched terminals can lose LAN access after sshd-session exits (#25934; Apple TN3179). Record the nearest session plus start time and matching slot PID; preserve earlier attribution while a live terminal daemon survives roand restarts. */
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'
import { ROAND_PID_FILENAME } from './roand-remote-host-support'

export const ROAND_LAUNCH_SSH_SESSION_FILENAME = '.roand-launch-ssh-session'

const LOCAL_NETWORK_PRIVACY_MAJOR = 15
// Bounds the ancestor walk; real chains are a few processes deep.
const MAX_ANCESTOR_DEPTH = 32

export function recordsRoandLaunchSshSession(host: RemoteHostPlatform): boolean {
  return host.os === 'darwin'
}

/** Choose the nearest sshd ancestor, which exits with this session; a listener farther up would remain alive. */
export function roandSshSessionAncestorShellFunction(): string {
  return (
    'roand_ssh_session() { roand_sp=$1; roand_si=0; ' +
    `while [ "$roand_si" -lt ${MAX_ANCESTOR_DEPTH} ]; do ` +
    'case "$roand_sp" in "" | *[!0-9]* | 0 | 1) return 1;; esac; ' +
    'roand_sc=$(ps -o comm= -p "$roand_sp" 2>/dev/null) || return 1; ' +
    'case "${roand_sc##*/}" in sshd*) ' +
    'roand_ss=$(ps -o lstart= -p "$roand_sp" 2>/dev/null) || return 1; ' +
    // Why unquoted: normalizes lstart's padding so a later read compares equal.
    'echo "$roand_sp" $roand_ss; return 0;; esac; ' +
    'roand_sp=$(ps -o ppid= -p "$roand_sp" 2>/dev/null | tr -d " "); ' +
    'roand_si=$((roand_si + 1)); done; return 1; };'
  )
}

/** Capture before detach without failing launch. */
export function captureRoandLaunchSshSessionCommand(): string {
  return (
    `${roandSshSessionAncestorShellFunction()} ` +
    'roand_session=$(roand_ssh_session "$$" 2>/dev/null) || roand_session=;'
  )
}

function recordPath(host: RemoteHostPlatform, userDataDir: string): string {
  return quotePosixShell(joinRemotePath(host, userDataDir, ROAND_LAUNCH_SSH_SESSION_FILENAME))
}

/** Return 0 for this root's live daemon, 1 for absence, 2 for unreadable argv; PID files alone may name recycled processes. */
function liveDaemonShellFunction(host: RemoteHostPlatform, userDataDir: string): string {
  const daemonDir = quotePosixShell(joinRemotePath(host, userDataDir, 'daemon'))
  return (
    `roand_daemon_live() { roand_ddir=${daemonDir}; for roand_df in "$roand_ddir"/daemon-v*.pid; do ` +
    '[ -f "$roand_df" ] || continue; ' +
    'roand_dp=$(sed -n \'s/.*"pid":\\([0-9][0-9]*\\).*/\\1/p\' "$roand_df" | head -n 1); ' +
    '[ -n "$roand_dp" ] || continue; ' +
    'kill -0 "$roand_dp" 2>/dev/null || continue; ' +
    'roand_da=$(ps -o args= -p "$roand_dp" 2>/dev/null); [ -n "$roand_da" ] || return 2; ' +
    'case "$roand_da" in *daemon-entry*"$roand_ddir"* | *"$roand_ddir"*daemon-entry*) return 0;; esac; ' +
    'done; return 1; };'
  )
}

/** After recording $!, preserve the live daemon's earlier session; otherwise record this launch's session. */
export function writeRoandLaunchSshSessionCommand(
  host: RemoteHostPlatform,
  userDataDir: string
): string {
  const file = recordPath(host, userDataDir)
  return (
    // First-deploy detach may run before roand creates its data root.
    `{ roand_bg=$!; ( umask 077; mkdir -p ${quotePosixShell(userDataDir)} ); ` +
    `${liveDaemonShellFunction(host, userDataDir)} ` +
    'roand_daemon_live; roand_dl=$?; ' +
    'if [ "$roand_dl" = 0 ]; then ' +
    `roand_prev=$(cat ${file}); rm -f ${file}; set -- $roand_prev; ` +
    `[ "$#" -lt 3 ] || { shift; ( umask 077; echo "$roand_bg" "$@" > ${file} ); }; ` +
    // Unreadable daemon identity leaves attribution unknown, never assigned to this launch.
    `elif [ "$roand_dl" = 2 ]; then rm -f ${file}; ` +
    `else rm -f ${file}; [ -z "$roand_session" ] || ` +
    `( umask 077; echo "$roand_bg" $roand_session > ${file} ); fi; :; } 2>/dev/null`
  )
}

export function roandLaunchSshSessionProbeCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string,
  userDataDir: string
): string {
  const file = recordPath(host, userDataDir)
  const pidFile = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_PID_FILENAME))
  return [
    'roand_mac=$(sw_vers -productVersion 2>/dev/null) || { echo NOT_APPLICABLE; exit 0; };',
    'roand_major=${roand_mac%%.*};',
    'case "$roand_major" in "" | *[!0-9]*) echo UNVERIFIABLE; exit 0;; esac;',
    `[ "$roand_major" -ge ${LOCAL_NETWORK_PRIVACY_MAJOR} ] || { echo NOT_APPLICABLE; exit 0; };`,
    `roand_rec=$(cat ${file} 2>/dev/null) || { echo NOT_RECORDED; exit 0; };`,
    `roand_pid=$(cat ${pidFile} 2>/dev/null);`,
    'set -- $roand_rec;',
    'case "$1:$2" in *[!0-9:]* | :* | *:) echo NOT_RECORDED; exit 0;; esac;',
    '[ "$1" = "$roand_pid" ] || { echo NOT_RECORDED; exit 0; };',
    'roand_sshd=$2; shift 2; roand_want=$*;',
    // A ps that can't list this shell can't prove another process absent.
    'ps -o pid= -p "$$" >/dev/null 2>&1 || { echo UNVERIFIABLE; exit 0; };',
    'roand_now=$(ps -o lstart= -p "$roand_sshd" 2>/dev/null); roand_now=$(echo $roand_now);',
    // A reused PID with another start time is a different process: the session is gone.
    'if [ -z "$roand_now" ] || [ "$roand_now" != "$roand_want" ]; then echo EXITED; else echo LIVE; fi'
  ].join(' ')
}

/** `not-recorded` covers older launches and clients: the condition is unknown, never assumed. */
export type RoandLaunchSshSession =
  | 'live'
  | 'exited'
  | 'unverifiable'
  | 'not-recorded'
  | 'not-applicable'

export function parseRoandLaunchSshSession(output: string): RoandLaunchSshSession {
  switch (output.trim().split('\n').pop()?.trim() ?? '') {
    case 'LIVE':
      return 'live'
    case 'EXITED':
      return 'exited'
    case 'NOT_RECORDED':
      return 'not-recorded'
    case 'NOT_APPLICABLE':
      return 'not-applicable'
    default:
      return 'unverifiable'
  }
}
