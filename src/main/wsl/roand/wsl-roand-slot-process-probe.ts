/** Whether any process runs from an roand slot: its server, or a terminal daemon a candidate spawned there, which outlives the candidate's stop. */
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { posixProcessArgsShellFunction } from '../../managed-server/install/roand-remote-host-support'
import { isRoandInstallDirLive } from '../../managed-server/install/roand-remote-gc'
import {
  execCommand,
  isUnconfirmedSshCommandTermination
} from '../../ssh/remote-exec/remote-exec-command'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'
import type { RoandSlotOptions } from '../../managed-server/activation/roand-recovery-slot'

// Every shell running this probe carries it in argv, so the probe never counts itself.
const PROBE_MARKER = '__ROAN_SLOT_PROCESS_PROBE__'

/** Prints LIVE, DEAD or UNKNOWN; anything unreadable is UNKNOWN. */
export function wslRoandSlotProcessProbeCommand(
  host: RemoteHostPlatform,
  slotDir: string,
  userDataDir: string
): string {
  const slot = quotePosixShell(`${slotDir.replace(/\/+$/u, '')}/`)
  const daemonDir = quotePosixShell(joinRemotePath(host, userDataDir, 'daemon'))
  const inSlot =
    'grep -F -e "$roand_slot" -e "$roand_real/" | ' + `grep -vF -- ${PROBE_MARKER} | grep -q .`
  return [
    `roand_slot=${slot}; roand_ddir=${daemonDir}; : ${PROBE_MARKER};`,
    // Node realpaths its entry, so a daemon behind a symlinked home names the resolved slot.
    'roand_real=$(cd "$roand_slot" 2>/dev/null && pwd -P) && [ -n "$roand_real" ] || { echo UNKNOWN; exit 0; };',
    posixProcessArgsShellFunction(),
    // A live daemon whose pid file names it must be identified, not skipped.
    'for roand_df in "$roand_ddir"/daemon-v*.pid; do [ -f "$roand_df" ] || continue;',
    'roand_dp=$(sed -n \'s/.*"pid":\\([0-9][0-9]*\\).*/\\1/p\' "$roand_df" | head -n 1);',
    '[ -n "$roand_dp" ] || continue; kill -0 "$roand_dp" 2>/dev/null || continue;',
    'roand_da=$(roand_args "$roand_dp") || { echo UNKNOWN; exit 0; };',
    `printf '%s\\n' "$roand_da" | ${inSlot} && { echo LIVE; exit 0; };`,
    'done;',
    // Capture first so the filters below never list themselves.
    'if roand_all=$(ps -ww -eo args= 2>/dev/null) && [ -n "$roand_all" ]; then :;',
    'elif [ -r /proc/self/cmdline ]; then',
    'roand_all=$(for roand_p in /proc/[0-9]*; do tr "\\000" " " < "$roand_p/cmdline" 2>/dev/null; echo; done);',
    'else echo UNKNOWN; exit 0; fi;',
    `if printf '%s\\n' "$roand_all" | ${inSlot}; then echo LIVE; else echo DEAD; fi`
  ].join(' ')
}

/** True unless both the server's pid file and a process scan prove nothing runs from the slot. */
export async function isWslRoandSlotInUse(
  slot: RoandSlotOptions,
  slotDir: string
): Promise<boolean> {
  if (await isRoandInstallDirLive(slot, slotDir)) {
    return true
  }
  try {
    const answer = await execCommand(
      slot.conn,
      wslRoandSlotProcessProbeCommand(slot.host, slotDir, slot.userDataDir),
      { wrapCommand: true, signal: slot.signal }
    )
    return answer.trim().split('\n').at(-1)?.trim() !== 'DEAD'
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    return true
  }
}
