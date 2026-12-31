import { setTimeout as delay } from 'node:timers/promises'

// Only for pre-dispatch checks or creation with a stable idempotency key.
// A failed check must never cause a second provider launch or user turn.
export async function retryLiveStartup<T>(
  signal: AbortSignal,
  check: () => Promise<T>,
  transient: (result: T) => boolean
): Promise<T> {
  const deadline = Date.now() + 10_000
  for (let attempt = 0; ; attempt++) {
    signal.throwIfAborted()
    const result = await check()
    const wait = 250 * 2 ** attempt
    // A single HTTP timeout may already exceed the backoff budget. Keep one
    // retry for a lost create response, using the original request body.
    if (!transient(result) || attempt >= 4 || (attempt > 0 && Date.now() + wait > deadline)) {
      return result
    }
    await delay(wait, undefined, { signal })
  }
}

export function temporarilyUnavailable(result: { status?: number; errorCode?: string }): boolean {
  return (
    result.errorCode === 'NETWORK_ERROR' ||
    result.errorCode === 'SERVICE_UNAVAILABLE' ||
    [0, 408, 502, 503, 504].includes(result.status ?? -1)
  )
}
