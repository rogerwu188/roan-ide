import { AsyncLocalStorage } from 'node:async_hooks'
import type { PoolProvider } from '../../../shared/roan/pool-selection'
import type { LiveAdapter, LiveModels, LiveSetup } from './live-protocol'

export type LiveStart = {
  adapter: LiveAdapter
  sessionId: string
  chatSessionId?: string
  resume?: string
  model?: string
  effort?: string
  instructions?: string
}

export type StartedLive = LiveSetup & { confirmClaude?: () => Promise<void> }

export type LiveAccess = {
  catalog: (adapter: LiveAdapter) => Promise<LiveModels>
  start: (input: LiveStart) => Promise<StartedLive>
  release: (id: string) => Promise<void>
  check: () => Promise<void>
  signal: AbortSignal
}

type DesktopPool = {
  selected: (agent: PoolProvider) => boolean
  catalogScope: () => string
  access: () => Promise<LiveAccess>
}

let desktop: DesktopPool | undefined

export function installLiveSource(source: DesktopPool): void {
  desktop = source
}

export function usesPool(agent: string): agent is PoolProvider {
  return (agent === 'claude' || agent === 'codex') && desktop?.selected(agent) === true
}

// Pin the decision across the async launch. A settings change must never select a personal command.
const acquisition = new AsyncLocalStorage<{ provider: PoolProvider; access: LiveAccess } | null>()

export function poolAcquisition(provider: PoolProvider): LiveAccess | undefined {
  const active = acquisition.getStore()
  return active?.provider === provider ? active.access : undefined
}

export async function withLiveSource<T>(
  provider: PoolProvider | null,
  acquire: () => Promise<T>,
  onStarted: (
    catalog: LiveModels,
    refresh: () => Promise<LiveModels>,
    input: LiveStart,
    signal: AbortSignal
  ) => void
): Promise<T> {
  if (!provider || !desktop) {
    return acquisition.run(null, acquire)
  }
  const client = await desktop.access()
  const access: LiveAccess = {
    ...client,
    async start(input) {
      const setup = await client.start(input)
      const catalog = setup.claude?.catalog ?? setup.codex?.catalog
      if (catalog) {
        onStarted(catalog, () => client.catalog(input.adapter), input, client.signal)
      }
      return setup
    }
  }
  return acquisition.run({ provider, access }, acquire)
}

export function poolCatalogScope(): string | undefined {
  return desktop?.catalogScope()
}

export async function poolCatalog(
  provider: PoolProvider,
  scope: string | undefined
): Promise<LiveModels> {
  if (!desktop || !usesPool(provider) || scope !== poolCatalogScope()) {
    throw new Error('Live source unavailable')
  }
  const access = await desktop.access()
  if (scope !== poolCatalogScope()) {
    throw new Error('Live source unavailable')
  }
  const models = await access.catalog(provider === 'claude' ? 'claude_code' : 'codex')
  if (scope !== poolCatalogScope()) {
    throw new Error('Live source unavailable')
  }
  return models
}
