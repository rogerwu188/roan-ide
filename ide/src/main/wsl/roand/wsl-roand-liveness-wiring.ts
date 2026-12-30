/** C7 supplies visible demand; these production probes serve the WSL liveness supervisor. */
import {
  probeThenWatchWslRoandBridges,
  type WslRoandBridgeActivity
} from './wsl-roand-bridge-activity'
import { pairedRuntimeConnectionFromOffer } from '../../../shared/remote-runtime/pairing/paired-runtime-connection'
import { parsePairingCode } from '../../../shared/remote-runtime/pairing/pairing'
import {
  type RoandTerminalCensus,
  UNVERIFIABLE_ROAND_TERMINAL_CENSUS
} from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import { requestRoandTerminalCensus } from '../../managed-server/lifecycle/roand-terminal-census-client'
import { subscribeSystemPowerLifecycle } from '../../power/system-power-lifecycle'
import {
  deferUntilWslDistroRunning,
  readSettledConfirmedRunningWslDistros
} from '../discovery/wsl-background-distro-gate'
import { readWslRoandLivenessRunning } from './wsl-roand-liveness-running-read'
import type { WslDistroHolder } from '../discovery/wsl-distro-holder-types'
import { readWslGuestIdentity } from '../execution/wsl-guest-process-identity'
import type { WslRoandConnection } from './wsl-roand-connection-types'
import type { WslRoandConnectionManager } from './wsl-roand-connection'
import { defaultWslRoandEnvironmentId } from './wsl-roand-deploy'
import { requireConfirmedRunning } from './wsl-roand-connection-errors'
import { WslRoandLivenessSupervisor } from './wsl-roand-liveness-supervisor'
import { createWslRoandHostTransport } from './wsl-roand-host-transport'
import { openWslRoandWatch } from './wsl-roand-watch'
import { isWslHostIdleStopped } from '../host-lifecycle/wsl-host-idle-stop'

function transportFor(distro: string, environmentId = defaultWslRoandEnvironmentId(distro)) {
  return createWslRoandHostTransport({
    target: { kind: 'wsl', id: environmentId, distro, label: distro }
  })
}

/** Every session counts (activation time 0): liveness asks how many survived, not how new. */
function collectWslRoandCensus(connection: WslRoandConnection): Promise<RoandTerminalCensus> {
  const offer = parsePairingCode(connection.pairingOffer)
  return offer
    ? requestRoandTerminalCensus(pairedRuntimeConnectionFromOffer(offer), 0)
    : Promise.resolve(UNVERIFIABLE_ROAND_TERMINAL_CENSUS)
}

export function createWslRoandLivenessSupervisor(options: {
  manager: WslRoandConnectionManager
  bridgeActivity: WslRoandBridgeActivity
  holder: WslDistroHolder
  hasUserVisibleWork: (distro: string) => boolean | Promise<boolean>
}): WslRoandLivenessSupervisor {
  return new WslRoandLivenessSupervisor({
    manager: options.manager,
    readRunning: readWslRoandLivenessRunning,
    readIdentity: (distro, roandPid) => readWslGuestIdentity(transportFor(distro), roandPid),
    openWatch: (connection) =>
      probeThenWatchWslRoandBridges(
        () =>
          openWslRoandWatch(
            transportFor(connection.distro, connection.environmentId),
            connection.remotePort
          ),
        options.bridgeActivity,
        connection.environmentId
      ),
    collectCensus: collectWslRoandCensus,
    hasUserVisibleWork: options.hasUserVisibleWork,
    // Registered hosts use the default id; the idle-stop close lands before the exit's settle ends.
    wasIdleStopped: (distro) => isWslHostIdleStopped(defaultWslRoandEnvironmentId(distro)),
    deferUntilRunning: deferUntilWslDistroRunning,
    requireRunning: async (distro) =>
      requireConfirmedRunning(await readSettledConfirmedRunningWslDistros(distro), distro),
    // Liveness is background work: the holder may re-spawn only into a distro that runs (E9).
    ensureHolder: (distro) =>
      options.holder.ensureHeld(distro, {
        requireRunning: async () =>
          requireConfirmedRunning(await readSettledConfirmedRunningWslDistros(distro), distro)
      }),
    subscribePower: subscribeSystemPowerLifecycle
  })
}
