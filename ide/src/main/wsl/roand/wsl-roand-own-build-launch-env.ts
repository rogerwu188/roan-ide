import { hostMallocTunablesLaunchEnv } from '../../memory/host-malloc-tunables'
import type { RoandHostTransport } from '../../managed-server/install/roand-host-transport'

/** An older slot would leak GLIBC_TUNABLES to user shells, so only this build's own slot gets it. */
export function withOwnBuildLaunchEnv<T extends RoandHostTransport>(
  conn: T,
  ownBuildVersion: () => string | null
): T {
  const roandLaunchEnv: RoandHostTransport['roandLaunchEnv'] = async (launch) => [
    ...((await conn.roandLaunchEnv?.(launch)) ?? []),
    ...(launch.fullVersion === ownBuildVersion() ? hostMallocTunablesLaunchEnv() : [])
  ]
  // Delegate rather than spread so prototype methods survive; #private fields would still need explicit forwarding.
  return Object.create(conn, { roandLaunchEnv: { value: roandLaunchEnv } })
}
