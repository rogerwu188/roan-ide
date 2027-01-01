// A switch can finish before the old transport reports its exit. Match the exact child.
const switched = new WeakMap<AbortSignal, number>()
const channels = new Map<string, { generation: string; signal: AbortSignal }>()

export function markSiteSwitch(signal: AbortSignal) {
  switched.set(signal, Date.now())
}

export function trackLiveGeneration(sessionId: string, generation: string, signal: AbortSignal) {
  channels.set(sessionId, { generation, signal })
}

export function exitedForSiteSwitch(
  sessionId: string,
  generation: string | undefined | null,
  observedAt: number
) {
  const channel = channels.get(sessionId)
  if (!channel || channel.generation !== generation) return false
  channels.delete(sessionId)
  const at = switched.get(channel.signal)
  return at !== undefined && observedAt >= at
}
