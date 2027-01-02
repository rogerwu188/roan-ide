import { runWithFinally } from '@/lib/run-with-finally'
import { useNativeChatViewGuard } from '../pane/ownership/native-chat-view-memory'
import { useCallback } from 'react'
import type { QueuedMessagesPendingAction } from './use-structured-agent-session-queued-messages'
const NONE_IN_FLIGHT: ReadonlyMap<string, QueuedMessagesPendingAction> = new Map()
export function useQueuePendingActions() {
  const [inFlight, setInFlight, readInFlight] = useNativeChatViewGuard(
    'queue-in-flight',
    NONE_IN_FLIGHT
  )
  const run = useCallback(
    async <T>(
      keys: readonly string[],
      pending: QueuedMessagesPendingAction,
      action: () => Promise<T>
    ): Promise<T | false> => {
      const held = readInFlight()
      if (keys.some((key) => held.has(key))) {
        return false
      }
      setInFlight((current) => new Map([...current, ...keys.map((key) => [key, pending] as const)]))
      return await runWithFinally(action, () => {
        const completed = new Set(keys)
        setInFlight((current) => {
          const next = new Map([...current].filter(([key]) => !completed.has(key)))
          return next.size === 0 ? NONE_IN_FLIGHT : next
        })
      })
    },
    [readInFlight, setInFlight]
  )

  return { inFlight, readInFlight, run }
}
