export type PoolProvider = 'claude' | 'codex'

export type PoolChatSupport = {
  mode: 'live' | 'tasks'
  providers: PoolProvider[]
}

export const poolProviders: readonly PoolProvider[] = ['claude', 'codex']

// Only a missing discovery endpoint permits a workspace upload. Authentication errors,
// temporary outages and a disabled adapter must never silently change the send method.
export function poolChatSupport(status: number, adapters: unknown): PoolChatSupport {
  if (status === 404) {
    return { mode: 'tasks', providers: [...poolProviders] }
  }
  if (status !== 200 || !Array.isArray(adapters) || adapters.length === 0) {
    return { mode: 'live', providers: [...poolProviders] }
  }
  const supported = new Set(adapters.map((entry) => entry?.adapter))
  return {
    mode: 'live',
    providers: poolProviders.filter((id) => supported.has(id === 'claude' ? 'claude_code' : id))
  }
}
