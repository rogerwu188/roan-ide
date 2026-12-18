/** The Linux account a WSL host runs as, its roand key, and any other account's roand in the distro (#49180). */
import { RoandHostUnsupportedError } from '../../roand/diagnostics/roand-host-unavailable'
import { execCommand } from '../../ssh/remote-exec/remote-exec-command'
import { createWslRoandHostTransport } from './wsl-roand-host-transport'
import { pinnedWslHostLinuxUser } from './wsl-roand-host-user'
import { roandPublicKeyCommand } from '../host-lifecycle/wsl-host-ssh-roand-conflict'
import type { WslRoandHostTarget } from './wsl-roand-host-target'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'

const USER_MARKER = '__ROAN_WSL_USER__ '
const KEY_MARKER = '__ROAN_WSL_KEY__ '
const PEER_MARKER = '__ROAN_WSL_PEER__ '
// Every managed roand's argv names its entry this way; the probe's own argv runs as this account.
const ROAND_ARGV = '/roand.js --json --bind '

/** Test seams: where the probe reads the process list, and the /proc it falls back to. */
type FactsSources = { processes: string; procRoot: string }

/**
 * `uid args` per process. Minimal distros ship no ps (#65477): there, read each process's
 * effective uid from /proc/<pid>/status and its argv from /proc/<pid>/cmdline.
 */
function procProcessesFunction(procRoot: string): string {
  return (
    `_roan_proc_processes() { for _roan_p in ${quotePosixShell(procRoot)}/[0-9]*; do _roan_u=; ` +
    'while read -r _roan_k _roan_r _roan_e _roan_rest; do ' +
    'if [ "$_roan_k" = Uid: ]; then _roan_u=$_roan_e; break; fi; ' +
    'done 2>/dev/null < "$_roan_p/status"; [ -n "$_roan_u" ] || continue; ' +
    'printf \'%s %s\\n\' "$_roan_u" "$(tr \'\\000\' \' \' 2>/dev/null < "$_roan_p/cmdline")"; done; };'
  )
}

const PROCESSES = '{ ps -eo uid=,args= 2>/dev/null || _roan_proc_processes; }'

/** Account and key lines, then the first other account running a managed roand here, if any. */
export function wslAccountFactsCommand(sources: Partial<FactsSources> = {}): string {
  return [
    procProcessesFunction(sources.procRoot ?? '/proc'),
    `_roan_me=$(id -u); printf '${USER_MARKER}%s %s\\n' "$_roan_me" "$(id -un 2>/dev/null)";`,
    `printf '${KEY_MARKER}%s\\n' "$(${roandPublicKeyCommand('$HOME')})";`,
    // Builtins only: minimal distros ship no awk (#65477).
    `_roan_peer=$(${sources.processes ?? PROCESSES} | while read -r _roan_uid _roan_args; do`,
    `[ "$_roan_uid" != "$_roan_me" ] || continue;`,
    `case "$_roan_uid $_roan_args" in (*${quotePosixShell(ROAND_ARGV)}*) printf %s "$_roan_uid"; break;; esac; done);`,
    `printf '${PEER_MARKER}%s %s\\n' "$_roan_peer" "$([ -n "$_roan_peer" ] && getent passwd "$_roan_peer" | cut -d: -f1)"`
  ].join(' ')
}

export const WSL_ACCOUNT_FACTS_COMMAND = wslAccountFactsCommand()

/** `name` is null when the account has no passwd entry, so nothing may pin it. */
export type WslLinuxAccount = { uid: string; name: string | null }

export type WslAccountFacts = {
  account?: WslLinuxAccount
  /** This account's roand host key, or null when it has none yet. */
  ownKey?: string | null
  /** Another account whose managed roand also runs in this distro (on its own port). */
  otherServerAccount?: WslLinuxAccount
}

function readAccount(line: string, marker: string): WslLinuxAccount | null | undefined {
  if (!line.startsWith(marker)) {
    return undefined
  }
  const [uid = '', name = ''] = line.slice(marker.length).trim().split(/\s+/)
  return /^\d+$/.test(uid) ? { uid, name: name || null } : null
}

/** Null when the lines aren't the command's two lines; otherwise whatever they proved. */
export function readWslAccountFacts(
  userLine: string,
  keyLine: string,
  peerLine: string
): WslAccountFacts | null {
  const account = readAccount(userLine, USER_MARKER)
  const peer = readAccount(peerLine, PEER_MARKER)
  if (account === undefined || peer === undefined || !keyLine.startsWith(KEY_MARKER)) {
    return null
  }
  const ownKey = keyLine.slice(KEY_MARKER.length).trim() || null
  return {
    ...(account ? { account, ownKey } : {}),
    ...(peer && peer.uid !== account?.uid ? { otherServerAccount: peer } : {})
  }
}

const warnedPeers = new Set<string>()

/** Each account's roand binds its own port, so they coexist; say once that two run here. */
export function noteWslOtherAccountServer(distro: string, other: WslLinuxAccount): void {
  const key = `${distro}\0${other.uid}`
  if (!warnedPeers.has(key)) {
    warnedPeers.add(key)
    console.warn(
      `[wsl-hosts] ${distro} also runs ROAN IDE’s server for the Linux user ${accountName(other)}; this host keeps its own account’s server and port.`
    )
  }
}

/** The distro's default account when the host is pinned to another; null when it's the same or unread. */
export async function readWslDefaultUserBesidePin(
  target: WslRoandHostTarget,
  signal: AbortSignal
): Promise<string | null> {
  const pinned = pinnedWslHostLinuxUser(target.distro)
  if (!pinned) {
    return null
  }
  // Its own wsl.exe, unpinned: only the default user's shell can say who that is.
  const transport = createWslRoandHostTransport({ target, user: null, commandLoops: false, signal })
  try {
    const name = (await execCommand(transport, 'id -un', { signal })).trim()
    return name && name !== pinned ? name : null
  } catch {
    return null
  } finally {
    transport.dispose()
  }
}

function accountName(account: WslLinuxAccount): string {
  return account.name ?? `uid ${account.uid}`
}

/** Final until the user's Connect: an unpinned host's default account isn't the paired server's. */
export class WslHostAccountChangedError extends RoandHostUnsupportedError {
  readonly code = 'wsl_host_account_changed'
  constructor(
    readonly distro: string,
    readonly account: WslLinuxAccount
  ) {
    // Neutral: a reset identity looks the same; only Connect's search can tell the user changed.
    super(
      `The ROAN IDE server for ${distro}’s default Linux user (${accountName(account)}) isn’t the one ` +
        'this desktop paired with. Click Connect to look for it under the distro’s other Linux ' +
        'users, or remove the WSL host and add it again to use this one.'
    )
    this.name = 'WslHostAccountChangedError'
  }
}

/** Final: no Linux user in the distro holds the paired server, so only a fresh Add helps. */
export class WslHostPairedAccountMissingError extends RoandHostUnsupportedError {
  readonly code = 'wsl_host_paired_account_missing'
  constructor(distro: string) {
    super(
      `No Linux user in ${distro} runs the ROAN IDE server this desktop paired with (it was ` +
        'reinstalled, its identity was reset, or ROAN IDE couldn’t look as root). Remove the WSL host ' +
        'and add it again.'
    )
    this.name = 'WslHostPairedAccountMissingError'
  }
}
