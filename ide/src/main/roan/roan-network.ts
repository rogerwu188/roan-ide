import { setTimeout as sleep } from 'node:timers/promises'

// Native fetch wraps socket and DNS failures in TypeError.cause.
export function retryDelay(failures: number, error?: unknown): number {
  const transport =
    error instanceof Error &&
    (error.cause || 'code' in error || error.name === 'AbortError' || error.name === 'TimeoutError')
  if (failures >= (transport ? 10 : 3)) {
    return 0
  }
  return Math.min(4000, 300 * 2 ** (failures - 1))
}

// Once the body is sent, storage and the scheduler may still be assembling or checking it.
export const UPLOAD_CONFIRMATION_MS = 120_000

export function idleTimeout(parent?: AbortSignal) {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  return {
    signal: parent ? AbortSignal.any([controller.signal, parent]) : controller.signal,
    start(ms = 30_000) {
      clearTimeout(timer)
      timer = setTimeout(() => controller.abort(), ms)
    },
    stop: () => clearTimeout(timer)
  }
}

const waiting: (() => void)[] = []
let active = 0

// Bound simultaneous storage requests across previews, files and parts.
export async function withTransferSlot<T>(run: () => Promise<T>): Promise<T> {
  if (active >= 12) {
    await new Promise<void>((resolve) => waiting.push(resolve))
  } else {
    active++
  }
  try {
    return await run()
  } finally {
    const next = waiting.shift()
    if (next) {
      next()
    } else {
      active--
    }
  }
}

export async function retryWait(ms: number, signal?: AbortSignal) {
  await sleep(ms, undefined, { signal })
}

// Start the other lanes only when the first response confirms the range.
export async function scheduleParts(
  size: number,
  step: number,
  read: (start: number, end: number, ready: () => void, signal: AbortSignal) => Promise<void>
) {
  const controller = new AbortController()
  const { signal } = controller
  let limit = 6
  let next = step
  let running = 0
  let parallel = false
  let sampled = performance.now()
  let previous = 0
  let received = 0
  let direction = 1
  let failure: unknown
  await new Promise<void>((resolve) => {
    function pump() {
      while (parallel && !signal.aborted && next < size && running < limit) {
        const start = next
        next += step
        void part(start)
      }
      if (!running) {
        resolve()
      }
    }
    async function part(start: number) {
      running++
      try {
        const end = Math.min(size, start + step)
        await read(
          start,
          end,
          () => {
            if (!parallel) {
              parallel = true
              pump()
            }
          },
          signal
        )
        received += end - start
        const now = performance.now()
        if (received >= step * limit) {
          const rate = received / Math.max(1, now - sampled)
          if (previous && rate < previous * 0.92) {
            direction *= -1
          }
          if (limit === 10) {
            direction = -1
          }
          if (limit === 2) {
            direction = 1
          }
          limit += direction
          sampled = now
          received = 0
          previous = rate
        }
      } catch (error) {
        if (!signal.aborted) {
          failure = error
          controller.abort()
        }
      } finally {
        running--
        pump()
      }
    }
    void part(0)
  })
  if (signal.aborted) {
    throw failure
  }
}
