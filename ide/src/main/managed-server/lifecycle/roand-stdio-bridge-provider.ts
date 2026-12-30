// Lost channels drop their sockets but keep the listener; tunnel reconnect logic owns recovery.
import { RoandStdioBridgeUnavailableError } from '../../roand/diagnostics/roand-host-unavailable'
import type { RoandHostTransport } from '../install/roand-host-transport'
import {
  checkRoandStdioBridge,
  openRoandStdioBridgeChannel,
  resolveRoandStdioBridge,
  type RoandStdioBridge
} from './roand-stdio-bridge'
import { listenRoandStdioBridge } from './roand-stdio-bridge-listener'

import type { RemoteCommandChannel } from '../install/remote-install-transport'
import type { SshConnection } from '../../ssh/connection/ssh-connection'
import type {
  PortForwardStartOptions,
  SshPortForwardProvider,
  StartedPortForward
} from '../../ssh/port-forwarding/ssh-port-forward-provider'

export type RoandStdioBridgeDependencies = {
  resolveBridge: (conn: RoandHostTransport, port: number) => Promise<RoandStdioBridge>
  checkBridge: (conn: RoandHostTransport, bridge: RoandStdioBridge) => Promise<unknown>
  openChannel: (conn: RoandHostTransport, bridge: RoandStdioBridge) => Promise<RemoteCommandChannel>
}

export const ROAND_STDIO_BRIDGE_DEPENDENCIES: RoandStdioBridgeDependencies = {
  resolveBridge: resolveRoandStdioBridge,
  checkBridge: checkRoandStdioBridge,
  openChannel: openRoandStdioBridgeChannel
}

export class RoandStdioBridgePortForwardProvider implements SshPortForwardProvider {
  constructor(
    private readonly dependencies: RoandStdioBridgeDependencies = ROAND_STDIO_BRIDGE_DEPENDENCIES
  ) {}

  canHandle(conn: SshConnection): boolean {
    return conn.getClient() !== null || conn.usesSystemSshTransport()
  }

  start(conn: SshConnection, options: PortForwardStartOptions): Promise<StartedPortForward> {
    return startRoandStdioBridge(conn, options, this.dependencies)
  }
}

export async function startRoandStdioBridge(
  host: RoandHostTransport,
  options: PortForwardStartOptions,
  deps: RoandStdioBridgeDependencies,
  maxChannels?: number
): Promise<StartedPortForward> {
  let bridge: Promise<RoandStdioBridge> | null = null
  // Retry failed bridge resolution on the next socket.
  const resolveBridge = (): Promise<RoandStdioBridge> => {
    bridge ??= deps.resolveBridge(host, options.remotePort).catch((error: unknown) => {
      bridge = null
      throw error
    })
    return bridge
  }
  try {
    await deps.checkBridge(host, await resolveBridge())
  } catch (error) {
    if (error instanceof RoandStdioBridgeUnavailableError) {
      throw error
    }
    // Lost contact does not prove bridge absence; let new sockets resolve it again.
    console.warn('[ssh] ROAN IDE stdio bridge check was unverifiable:', error)
  }
  return listenRoandStdioBridge(
    options,
    async () => {
      const resolved = await resolveBridge()
      return { channel: await deps.openChannel(host, resolved), mode: resolved.mode }
    },
    maxChannels
  )
}
