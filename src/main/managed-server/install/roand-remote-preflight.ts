import { randomUUID } from 'node:crypto'
import { ROAND_NODE_RUNTIME_IDENTITY } from '../../../shared/remote-runtime/roand-distribution/roand-node-runtime-identity'
import { ROAND_NODE_RUNTIME_MARKER_FILENAME } from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { ROAND_STANDALONE_POSIX_EXECUTABLE } from '../../../shared/remote-runtime/roand-distribution/roand-standalone-executable'
import {
  ROAND_PROFILE_PREFLIGHT_FLAG,
  ROAND_PROFILE_PREFLIGHT_TIMEOUT_MS,
  ROAND_RECORD_STARTUP_QUALIFICATION_ENV,
  parseRoandProfilePreflight,
  type RoandPreflightRuntimeIdentity,
  type RoandProfilePreflightResponse
} from '../../../shared/remote-runtime/roand-distribution/roand-profile-preflight'
import { assertPosixRoandHost } from './roand-remote-host-support'
import {
  roandWindowsNodeCommandLine,
  roandWindowsSlotOpCommand,
  readRoandWindowsEncodedAnswer
} from './roand-remote-windows-node'
import { readWindowsRoandSlotEntry } from './roand-remote-launch-windows'
import { ROAND_WINDOWS_RUNTIME_MARKER } from '../host-state/roand-windows-host-script'
import { roandNodeSlotRuntimeCommand, selectRoandSlotEntryCommand } from './roand-remote-runtime'
import { execCommand, isSshCommandExitError } from '../../ssh/remote-exec/remote-exec-command'
import { SYSTEM_SSH_TRANSPORT_EXIT_CODE } from '../../ssh/system-transport/system-ssh-operation-lifecycle'
import { errorMessage } from '../../../shared/errors/error-message'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'
import type { RoandHostTransport } from './roand-host-transport'

/** The preflight timed out or lost its channel before the host answered, so it proves nothing about the host. */
export class RoandPreflightUnansweredError extends Error {
  constructor(cause: unknown) {
    super(errorMessage(cause), { cause })
    this.name = 'RoandPreflightUnansweredError'
  }
}

export function roandProfilePreflightCommand(
  host: RemoteHostPlatform,
  directory: string,
  nonce: string,
  probeDaemonsUnder?: string,
  recordStartupQualification = false
): string {
  assertPosixRoandHost(host)
  const standalone = quotePosixShell(
    joinRemotePath(host, directory, ROAND_STANDALONE_POSIX_EXECUTABLE)
  )
  // New candidates use either a standalone binary or pinned Node; host Node fallback could mask an incomplete slot.
  const marker = quotePosixShell(
    joinRemotePath(host, directory, ROAND_NODE_RUNTIME_MARKER_FILENAME)
  )
  const launch = [
    'ROAN_BACKGROUND_LAUNCH=1',
    ...(recordStartupQualification ? [`${ROAND_RECORD_STARTUP_QUALIFICATION_ENV}=1`] : []),
    '"$roand_runtime"',
    '${roand_entry:+"$roand_entry"}',
    ROAND_PROFILE_PREFLIGHT_FLAG,
    quotePosixShell(nonce),
    ...(probeDaemonsUnder === undefined ? [] : [quotePosixShell(probeDaemonsUnder)])
  ].join(' ')
  return (
    `if [ -x ${standalone} ]; then roand_runtime=${standalone}; roand_entry=; ` +
    `elif [ -e ${marker} ]; then ${roandNodeSlotRuntimeCommand(host, directory)}${selectRoandSlotEntryCommand(host, directory)}; ` +
    `else exit 78; fi; unset BUN_BE_BUN BUN_OPTIONS; ${launch}`
  )
}

/** Qualify the candidate; given the served data root, it also names the daemon generations alive there. */
export async function preflightInstalledRoand(options: {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  remoteInstallDir: string
  probeDaemonsUnder?: string
  /** POSIX only: the candidate records its startup qualification once its full check passes. */
  recordStartupQualification?: boolean
  fullVersion: string
  /** Override for cross-version updates whose bundled Node differs from the running build's pin. */
  expectedRuntimeIdentity?: RoandPreflightRuntimeIdentity
  signal?: AbortSignal
}): Promise<RoandProfilePreflightResponse> {
  const nonce = randomUUID()
  const command = isWindowsRemoteHost(options.host)
    ? await windowsRoandProfilePreflightCommand(options, nonce)
    : roandProfilePreflightCommand(
        options.host,
        options.remoteInstallDir,
        nonce,
        options.probeDaemonsUnder,
        options.recordStartupQualification
      )
  const output = await execPreflightCommand(options.conn, command, {
    signal: options.signal,
    timeoutMs: ROAND_PROFILE_PREFLIGHT_TIMEOUT_MS,
    wrapCommand: !isWindowsRemoteHost(options.host)
  })
  return parseRoandProfilePreflight(
    output,
    nonce,
    options.expectedRuntimeIdentity ?? [
      ROAND_NODE_RUNTIME_IDENTITY,
      { runtime: 'bun', runtimeVersion: '*' }
    ],
    options.fullVersion
  )
}

async function execPreflightCommand(
  conn: RoandHostTransport,
  command: string,
  options: NonNullable<Parameters<typeof execCommand>[2]>
): Promise<string> {
  const systemSsh = conn.usesSystemSshTransport?.() === true
  try {
    return await execCommand(conn, command, options)
  } catch (error) {
    // Only the remote command's own exit is the host's answer; OpenSSH exits 255 for itself.
    const hostExited =
      isSshCommandExitError(error) &&
      !(systemSsh && error.exitCode === SYSTEM_SSH_TRANSPORT_EXIT_CODE)
    if (hostExited || options.signal?.aborted) {
      throw error
    }
    throw new RoandPreflightUnansweredError(error)
  }
}

// Windows uses plain argv; roand opens no window and needs no background-launch environment.
async function windowsRoandProfilePreflightCommand(
  options: {
    conn: RoandHostTransport
    host: RemoteHostPlatform
    remoteInstallDir: string
    probeDaemonsUnder?: string
    signal?: AbortSignal
  },
  nonce: string
): Promise<string> {
  const { host, remoteInstallDir } = options
  const slotAnswer = await execPreflightCommand(
    options.conn,
    roandWindowsSlotOpCommand(host, remoteInstallDir, 'slot-runtime', [remoteInstallDir]),
    { signal: options.signal, wrapCommand: false }
  )
  const runtime = readRoandWindowsEncodedAnswer(slotAnswer, ROAND_WINDOWS_RUNTIME_MARKER)
  if (!runtime) {
    throw new Error('The Windows host did not name the runtime this roand slot needs.')
  }
  const slotEntry = readWindowsRoandSlotEntry(slotAnswer, host, remoteInstallDir)
  return roandWindowsNodeCommandLine(runtime, [
    ...(slotEntry ? [slotEntry] : []),
    ROAND_PROFILE_PREFLIGHT_FLAG,
    nonce,
    ...(options.probeDaemonsUnder === undefined ? [] : [options.probeDaemonsUnder])
  ])
}
