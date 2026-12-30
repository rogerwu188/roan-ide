import { resolveEnvironment } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import type { RoandManagedServing } from './roand-managed-serving'
import { verifyManagedTunnelServing } from './roand-managed-tunnel'

/** Return unverifiable on failures rather than throwing. */
export function verifyRoandManagedServing(
  userDataPath: string,
  selector: string
): Promise<RoandManagedServing> {
  return Promise.resolve()
    .then(async () => verifyManagedTunnelServing(await resolveEnvironment(userDataPath, selector)))
    .catch((error: unknown) => ({ state: 'unverifiable', detail: String(error) }))
}
