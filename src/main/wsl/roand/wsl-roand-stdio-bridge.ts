/** D2: each accepted loopback socket owns a pinned-Node wsl.exe stdio bridge. Avoid WSL localhost forwarding, whose startup refusal window and network-mode dependence make it unreliable. */
import {
  observeWslRoandBridgeChannel,
  type WslRoandBridgeChannelEvents
} from './wsl-roand-bridge-activity'
import type { RoandHostTransport } from '../../managed-server/install/roand-host-transport'
import {
  ROAND_STDIO_BRIDGE_DEPENDENCIES,
  startRoandStdioBridge,
  type RoandStdioBridgeDependencies
} from '../../managed-server/lifecycle/roand-stdio-bridge-provider'
import type { StartedPortForward } from '../../ssh/port-forwarding/ssh-port-forward-provider'
import { wasWslDistroLastSeenRunningSettled } from '../discovery/wsl-background-distro-gate'
import { WSL_UNC_RUNNING_LEASE_MS } from '../filesystem/wsl-path-blocked-distro'
import { assertWslUncPathRunning } from '../filesystem/wsl-unc-access-gate'

// One wsl.exe per socket and no SSH MaxSessions to share; this only bounds a leaky client's spawns.
const WSL_ROAND_STDIO_BRIDGE_MAX_CHANNELS = 64

export type WslRoandStdioBridgeOptions = {
  environmentId: string
  /** The distro each bridge child runs in; a dial is refused while it is stopped (E9). */
  distro: string
  /** roand's loopback port inside the distro. */
  remotePort: number
  /** 0 picks a free one. */
  localPort: number
  label: string
  /** Each bridged socket's lifetime, for the liveness watch that rides the desktop's sockets. */
  events?: WslRoandBridgeChannelEvents
}

export function listenWslRoandStdioBridge(
  transport: RoandHostTransport,
  options: WslRoandStdioBridgeOptions,
  dependencies: RoandStdioBridgeDependencies = ROAND_STDIO_BRIDGE_DEPENDENCIES
): Promise<StartedPortForward> {
  const { distro, events } = options
  return startRoandStdioBridge(
    transport,
    {
      id: `wsl-roand:${options.environmentId}`,
      connectionId: options.environmentId,
      localHost: '127.0.0.1',
      localPort: options.localPort,
      remoteHost: '127.0.0.1',
      remotePort: options.remotePort,
      label: options.label
    },
    {
      ...dependencies,
      openChannel: async (conn, bridge) => {
        // Without a live bridge, an external stop can go unnoticed and the next spawn would boot WSL.
        if (
          !events?.proving() ||
          !wasWslDistroLastSeenRunningSettled(distro, { maxAgeMs: WSL_UNC_RUNNING_LEASE_MS })
        ) {
          await assertWslUncPathRunning('', distro, { fresh: true })
        }
        const channel = await dependencies.openChannel(conn, bridge)
        return events ? observeWslRoandBridgeChannel(channel, events) : channel
      }
    },
    WSL_ROAND_STDIO_BRIDGE_MAX_CHANNELS
  )
}

type WslRoandStdioBridgeListen = (
  transport: RoandHostTransport,
  options: WslRoandStdioBridgeOptions
) => Promise<StartedPortForward>

/** A persisted local port may be taken by now; a free one beats no connection. */
export async function listenWslRoandStdioBridgeOnPreferredPort(
  transport: RoandHostTransport,
  options: WslRoandStdioBridgeOptions,
  listen: WslRoandStdioBridgeListen = listenWslRoandStdioBridge
): Promise<StartedPortForward> {
  try {
    return await listen(transport, options)
  } catch (error) {
    if (options.localPort === 0) {
      throw error
    }
    console.warn(
      `[wsl] Could not rebind local port ${options.localPort}; picking another:`,
      error instanceof Error ? error.message : error
    )
    return listen(transport, { ...options, localPort: 0 })
  }
}
