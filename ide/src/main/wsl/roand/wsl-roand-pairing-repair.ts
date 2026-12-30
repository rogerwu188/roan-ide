/** Use the managed SSH repair gate for refused WSL enrollment: serialize, cap attempts and require the pinned host key. Read new offers inside the local distro. */
import { resolveEnvironment } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import {
  findWslHostDeployment,
  refreshWslHostPairing
} from '../../../shared/remote-runtime/host-store/runtime-environment-wsl-host-store'
import type { KnownRuntimeEnvironment } from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { readActiveManagedRoandReadiness } from '../../managed-server/lifecycle/roand-managed-bound-port'
import {
  ManagedRoandPairingRepairs,
  type ManagedRoandPairingRepairDeps
} from '../../managed-server/lifecycle/roand-managed-pairing-repair'

import { RoandManagedPairingRepairFailedError } from '../../managed-server/lifecycle/roand-managed-pairing-repair-failure'
import { notifyManagedRoandPairingRepaired } from '../../managed-server/lifecycle/roand-managed-pairing-repaired-listener'
import type { WslRoandHostTarget } from './wsl-roand-host-target'
import { type WslRoandHostTransport, createWslRoandHostTransport } from './wsl-roand-host-transport'
import type { WslRoandPairingRecovery } from './wsl-roand-pairing-identity'

type WslRoandHostAccess = { target: WslRoandHostTarget; connection: WslRoandHostTransport }

export function liveWslRoandPairingRepairDeps(
  userDataPath: string
): ManagedRoandPairingRepairDeps<WslRoandHostAccess> {
  const record = async (environmentId: string) => {
    const found = await findWslHostDeployment(userDataPath, environmentId)
    if (!found) {
      throw new RoandManagedPairingRepairFailedError('this server is not a WSL host')
    }
    return found
  }
  return {
    resolve: async (environmentId) => await resolveEnvironment(userDataPath, environmentId),
    connect: async (environment: KnownRuntimeEnvironment) => {
      const target: WslRoandHostTarget = {
        kind: 'wsl',
        id: environment.id,
        distro: (await record(environment.id)).distro,
        label: environment.name
      }
      return { target, connection: createWslRoandHostTransport({ target }) }
    },
    readReadiness: async (access) => {
      try {
        return await readActiveManagedRoandReadiness(access)
      } finally {
        access.connection.dispose()
      }
    },
    ports: async (environment) => {
      const found = await findWslHostDeployment(userDataPath, environment.id)
      return found ? { localPort: found.localPort, remotePort: found.remotePort } : null
    },
    refresh: async (environmentId, pairingCode) => {
      const { localPort, remotePort } = await record(environmentId)
      return (
        await refreshWslHostPairing(userDataPath, environmentId, {
          pairingCode,
          localPort,
          remotePort
        })
      ).environment
    },
    repaired: notifyManagedRoandPairingRepaired,
    now: Date.now
  }
}

/** One gate per desktop, so the cap and a standing failure hold across every WSL connect. */
export function createWslRoandPairingRecovery(
  userDataPath: string,
  deps: ManagedRoandPairingRepairDeps<WslRoandHostAccess> = liveWslRoandPairingRepairDeps(
    userDataPath
  )
): Omit<WslRoandPairingRecovery, 'environmentId'> {
  return { repairs: new ManagedRoandPairingRepairs(deps), resolve: deps.resolve }
}
