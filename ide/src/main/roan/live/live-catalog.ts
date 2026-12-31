import type { PoolProvider } from '../../../shared/roan/pool-selection'
import { liveModelLabel } from '../../../shared/roan/live-model-label'
import type { AgentModelCatalogResolvedProbe } from '../../native-chat/agent-model-catalog/agent-model-catalog-discovery'
import { poolCatalog, poolCatalogScope } from './live-source'

export function liveModelProbe(provider: PoolProvider): AgentModelCatalogResolvedProbe {
  const scope = poolCatalogScope()
  return {
    identity: { provider, source: 'example-project', scope, labels: 2 },
    async run(signal) {
      signal?.throwIfAborted()
      const catalog = await poolCatalog(provider, scope)
      signal?.throwIfAborted()
      const efforts = (catalog.efforts ?? []).map((value) => ({ value, label: value }))
      return {
        origin: 'probe',
        complete: true,
        accountKnown: true,
        canPersistVerification: false,
        models: catalog.models.map((id) => ({
          id,
          label: liveModelLabel(provider, id),
          efforts,
          isDefault: catalog.default_model === id
        })),
        configured: { model: catalog.default_model }
      }
    }
  }
}
