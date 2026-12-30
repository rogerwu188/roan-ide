import type { NodeRuntimeTarget } from '../../../shared/node-runtime/node-runtime-pin'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import { readRoandActivationRecord } from '../activation/roand-activation-record-store'
import { resolveRoandRuntimeTarget } from '../lifecycle/roand-runtime-target'
import { LINUX_LIBC_FIRST_PROBE } from '../../node-runtime/linux-libc-probe'
import { execCommand } from '../../ssh/remote-exec/remote-exec-command'
import { prepareWindowsRoandHost } from '../host-state/roand-windows-host-preparation'
import {
  isWslRoandHostTarget,
  type RoandHostTarget,
  type RoandHostTransport
} from './roand-host-transport'
import {
  decideRoandMachineHome,
  roandMachineDataRoot,
  roandMachineHomeDir,
  roandMachineHomeProbeCommand,
  roandMachineOwnershipUnresolvedMessage,
  parseRoandMachineHomeProbe
} from '../host-state/roand-machine-home'
import {
  roandMachineClaimCommand,
  readRoandMachineClaimAnswer
} from '../host-state/roand-machine-claim-command'
import { execRoandRemote, type RoandRemoteExecTarget } from './roand-remote-runtime-control'
import { readRemoteHomeCommand } from '../../ssh/remote-exec/ssh-remote-commands'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  normalizeRemoteHome,
  validateRemoteHome,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'
import { detectRemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform-detection'
import { RoandHostUnsupportedError } from '../../roand/diagnostics/roand-host-unavailable'
import { rememberSshHostPlatform } from '../../ssh/remote-host/ssh-host-platform-memo'

/** Default SSH generic retains compatibility with lifecycle consumers requiring SSH-only fields. */
export type RoandRemoteContext<Target extends RoandHostTarget = SshTarget> = {
  activationRecord: RoandActivationRecord
  /** Select a compatible runtime when host glibc is below the default pin's floor. */
  serverTarget: NodeRuntimeTarget
  connection: RoandHostTransport
  host: RemoteHostPlatform
  /** Login or machine-specific home for shared-home isolation; userDataDir must follow the same owner. */
  remoteHome: string
  target: Target
  userDataDir: string
}

export async function resolveRoandRemoteContext<Target extends RoandHostTarget = SshTarget>(
  target: Target,
  connection: RoandHostTransport,
  signal?: AbortSignal,
  detectedHost?: RemoteHostPlatform,
  /**
   * Facts the caller already read on this host. `loginHome` serves only login-home placement;
   * `firstLibcProbeOutput` answers the libc probe's first command, whose fallbacks still run.
   */
  known: {
    loginHome?: string
    firstLibcProbeOutput?: string
    /** Replaces the plain activation record read; WSL reads its connect snapshot here. */
    readActivationRecord?: (
      target: RoandRemoteExecTarget & { remoteHome: string; userDataDir: string }
    ) => Promise<RoandActivationRecord>
  } = {}
): Promise<RoandRemoteContext<Target>> {
  const host = detectedHost ?? (await detectRemoteHostPlatform(connection, { signal }))
  if (!host) {
    throw new RoandHostUnsupportedError(
      isWslRoandHostTarget(target)
        ? 'ROAN IDE’s server doesn’t support this WSL distro’s platform. Use an x64 or arm64 Linux distro.'
        : 'ROAN IDE’s server doesn’t support this SSH host’s platform.'
    )
  }
  const remote = { conn: connection, host, signal }
  const { roandHome: remoteHome, userDataDir } = await resolveRoandMachineHome(
    remote,
    !isWslRoandHostTarget(target),
    known.loginHome
  )
  let firstLibcProbeOutput = known.firstLibcProbeOutput
  const serverTarget = await resolveRoandRuntimeTarget({
    conn: connection,
    host,
    signal,
    ...(firstLibcProbeOutput === undefined
      ? {}
      : {
          exec: async (command: string) => {
            if (command === LINUX_LIBC_FIRST_PROBE && firstLibcProbeOutput !== undefined) {
              const output = firstLibcProbeOutput
              firstLibcProbeOutput = undefined
              return output
            }
            // The fallbacks run exactly as the default exec would.
            return execCommand(connection, command, { signal })
          }
        })
  })
  if (!isWslRoandHostTarget(target)) {
    rememberSshHostPlatform(target.id, host, serverTarget)
  }
  if (isWindowsRemoteHost(host)) {
    // Prepare pinned Node before even reading activation state on Windows.
    await prepareWindowsRoandHost({
      conn: connection,
      host,
      remoteHome,
      serverTarget,
      signal
    })
  }
  const activationRecord = await (known.readActivationRecord ?? readRoandActivationRecord)({
    ...remote,
    remoteHome,
    userDataDir
  })
  return {
    activationRecord,
    serverTarget,
    connection,
    host,
    remoteHome,
    target,
    userDataDir
  }
}

/** Resolve per-machine state for shared POSIX homes; Windows and WSL retain login-home placement. */
export async function resolveRoandMachineHome(
  remote: RoandRemoteExecTarget,
  keyByMachine: boolean,
  knownLoginHome?: string
): Promise<{ loginHome: string; roandHome: string; userDataDir: string }> {
  const { host } = remote
  if (!keyByMachine || isWindowsRemoteHost(host)) {
    const loginHome = normalizeRemoteHome(
      knownLoginHome ?? (await execRoandRemote(remote, readRemoteHomeCommand(host))),
      host
    )
    if (!validateRemoteHome(loginHome, host)) {
      throw new Error(`Remote home is not a valid path: ${loginHome.slice(0, 100)}`)
    }
    return {
      loginHome,
      roandHome: loginHome,
      userDataDir: joinRemotePath(host, loginHome, '.roan')
    }
  }
  const probe = parseRoandMachineHomeProbe(
    await execRoandRemote(remote, roandMachineHomeProbeCommand(host)),
    host
  )
  const { loginHome } = probe
  let decision = decideRoandMachineHome(probe, host)
  if (decision.kind === 'unresolved') {
    throw new Error(
      roandMachineOwnershipUnresolvedMessage(
        decision.machineKey,
        probe.identity?.hostname ?? null,
        decision.cause
      )
    )
  }
  if (decision.kind === 'claim') {
    const won = readRoandMachineClaimAnswer(
      await execRoandRemote(remote, roandMachineClaimCommand(host, loginHome, decision.machineKey))
    )
    if (won.state !== 'present') {
      throw new Error(won.message)
    }
    decision =
      won.machineKey === decision.machineKey
        ? { kind: 'login-home' }
        : { kind: 'machine-home', machineKey: decision.machineKey }
  }
  if (decision.kind === 'login-home') {
    return {
      loginHome,
      roandHome: loginHome,
      userDataDir: joinRemotePath(host, loginHome, '.roan')
    }
  }
  const roandHome = roandMachineHomeDir(host, loginHome, decision.machineKey)
  await execRoandRemote(remote, `umask 077; mkdir -p ${quotePosixShell(roandHome)}`)
  return {
    loginHome,
    roandHome,
    userDataDir: roandMachineDataRoot(host, loginHome, decision.machineKey)
  }
}
