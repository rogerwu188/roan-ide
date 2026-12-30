// Preferred ports may belong to other runtimes; tunnel to the active slot's published bound port.
import {
  getRuntimeSshAccess,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import type { ServeReadiness } from '../../server/serve-readiness'
import { managedRoandInstallDir } from './roand-managed-runtime-context'
import { resolveRoandRemoteContext } from '../install/roand-remote-context'
import {
  parseRoandReadinessWaitOutput,
  readRoandReadinessNowCommand
} from '../install/roand-remote-readiness-wait'
import {
  execRoandRemote,
  type RoandRemoteExecTarget
} from '../install/roand-remote-runtime-control'
import type { RoandHostTarget, RoandHostTransport } from '../install/roand-host-transport'
import { parsePairingCode } from '../../../shared/remote-runtime/pairing/pairing'

export type RoandTunnelPortInput = {
  environment: KnownRuntimeEnvironment
  target: SshTarget
  connection: RoandHostTransport
}

export function roandBoundPort(readiness: Pick<ServeReadiness, 'boundEndpoint'>): number | null {
  if (!readiness.boundEndpoint) {
    return null
  }
  try {
    const port = Number(new URL(readiness.boundEndpoint).port)
    return Number.isInteger(port) && port > 0 && port <= 65_535 ? port : null
  } catch {
    return null
  }
}

async function readManagedRoandSlotReadiness(
  target: RoandRemoteExecTarget & { remoteInstallDir: string }
): Promise<ServeReadiness | null> {
  const parsed = parseRoandReadinessWaitOutput(
    target.host,
    await execRoandRemote(
      target,
      readRoandReadinessNowCommand(target.host, target.remoteInstallDir)
    )
  )
  return parsed.state === 'ready' ? parsed.readiness : null
}

export async function readActiveManagedRoandReadiness(input: {
  target: RoandHostTarget
  connection: RoandHostTransport
}): Promise<ServeReadiness | null> {
  const context = await resolveRoandRemoteContext(input.target, input.connection)
  const active = context.activationRecord.active
  if (!active) {
    return null
  }
  return readManagedRoandSlotReadiness({
    conn: context.connection,
    host: context.host,
    remoteHome: context.remoteHome,
    remoteInstallDir: managedRoandInstallDir(context, active)
  })
}

async function readActiveSlotBoundPort(input: RoandTunnelPortInput): Promise<number | null> {
  if (!input.environment.roandDeployment) {
    return null
  }
  const readiness = await readActiveManagedRoandReadiness(input)
  return readiness ? roandBoundPort(readiness) : null
}

export async function resolveManagedRoandTunnelPort(input: RoandTunnelPortInput): Promise<number> {
  const access = getRuntimeSshAccess(input.environment)
  if (!access) {
    throw new Error('Managed roand environment is missing its SSH tunnel dependency.')
  }
  try {
    return (await readActiveSlotBoundPort(input)) ?? access.remotePort
  } catch (error) {
    // Post-forward identity validation still detects a wrong server when falling back.
    console.warn(
      '[ssh] Could not read the managed ROAN IDE server port; trying the preferred one:',
      error
    )
    return access.remotePort
  }
}

/** Missing or unreadable published ports never justify moving an existing tunnel. */
export async function readManagedRoandPublishedPort(
  input: RoandTunnelPortInput
): Promise<number | null> {
  try {
    return await readActiveSlotBoundPort(input)
  } catch {
    return null
  }
}

/** The server key the active slot offers to new pairings; null when unpublished or unreadable. */
export async function readManagedRoandPublishedKey(
  input: RoandTunnelPortInput
): Promise<string | null> {
  if (!input.environment.roandDeployment) {
    return null
  }
  try {
    const readiness = await readActiveManagedRoandReadiness(input)
    return readiness?.pairing.available
      ? (parsePairingCode(readiness.pairing.url)?.publicKeyB64 ?? null)
      : null
  } catch {
    return null
  }
}
