import type { ServeReadiness } from '../../server/serve-readiness'
import type { RoanRuntimeRpcServer } from '../../runtime/rpc/server/runtime-rpc'
import { buildServePairingReadiness } from '../../server/serve-pairing-readiness'
import type { RoandHealth } from '../diagnostics/roand-health'
import type { RoandOptions } from './roand-start-contract'

export async function buildRoandServeReadiness(input: {
  options: RoandOptions
  runtimeId: string
  rpc: Pick<RoanRuntimeRpcServer, 'getWebSocketEndpoint' | 'createPairingOffer'>
  collectHealth: () => Promise<RoandHealth>
}): Promise<ServeReadiness> {
  return {
    runtimeId: input.runtimeId,
    ...(await buildServePairingReadiness(input.options, input.rpc)),
    // WSL CLI reconciliation runs only in desktop launch, so no repair is pending here.
    managedWslCliReconciliation: 'settled',
    // Deployers inspect readiness health to reject hosts whose terminal daemon is unavailable.
    health: await input.collectHealth()
  }
}
