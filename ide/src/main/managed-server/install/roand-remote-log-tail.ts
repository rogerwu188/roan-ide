// Decorate logged errors with a bounded redacted host tail, never telemetry; missing host evidence preserves the original failure.
import { redactString } from '../../../shared/observability/redactor'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { ROAND_LOG_FILENAME } from './roand-remote-host-support'
import { execCommand } from '../../ssh/remote-exec/remote-exec-command'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'
import {
  roandWindowsSlotOpCommand,
  readRoandWindowsEncodedAnswer
} from './roand-remote-windows-node'
import { ROAND_WINDOWS_LOG_TAIL_MARKER } from '../host-state/roand-windows-host-script'
import type { RoandRemoteExecTarget } from './roand-remote-runtime-control'

export const ROAND_LOG_TAIL_LINES = 40
export const ROAND_LOG_TAIL_MAX_BYTES = 8 * 1024
// Error decoration must not add an unbounded delay.
const ROAND_LOG_TAIL_TIMEOUT_MS = 10_000

export function roandLogTailCommand(host: RemoteHostPlatform, slotDir: string): string {
  const log = joinRemotePath(host, slotDir, ROAND_LOG_FILENAME)
  if (isWindowsRemoteHost(host)) {
    return roandWindowsSlotOpCommand(host, slotDir, 'log-tail', [
      log,
      String(ROAND_LOG_TAIL_MAX_BYTES)
    ])
  }
  return `tail -c ${ROAND_LOG_TAIL_MAX_BYTES} ${quotePosixShell(log)} 2>/dev/null || true`
}

export function parseRoandLogTail(host: RemoteHostPlatform, output: string): string | null {
  const raw = isWindowsRemoteHost(host)
    ? (readRoandWindowsEncodedAnswer(output, ROAND_WINDOWS_LOG_TAIL_MARKER) ?? '')
    : output
  const bounded = Buffer.from(raw, 'utf8').subarray(-ROAND_LOG_TAIL_MAX_BYTES).toString('utf8')
  const lines = bounded.replace(/\s+$/u, '').split(/\r?\n/u).slice(-ROAND_LOG_TAIL_LINES)
  const tail = redactString(lines.join('\n'))
  return tail.trim() ? tail : null
}

async function readRoandLogTail(
  target: RoandRemoteExecTarget,
  slotDir: string
): Promise<string | null> {
  try {
    // Observe cancellation failures without reusing the already-aborted request signal.
    const output = await execCommand(target.conn, roandLogTailCommand(target.host, slotDir), {
      wrapCommand: target.host.commandDialect !== 'powershell',
      timeoutMs: ROAND_LOG_TAIL_TIMEOUT_MS
    })
    return parseRoandLogTail(target.host, output)
  } catch (error) {
    console.warn('[ssh] Could not read the roand.log tail:', error)
    return null
  }
}

export async function withRoandLogTail(
  target: RoandRemoteExecTarget,
  slotDir: string,
  message: string
): Promise<string> {
  const tail = await readRoandLogTail(target, slotDir)
  return tail ? `${message}\nLast lines of roand.log:\n${tail}` : message
}
