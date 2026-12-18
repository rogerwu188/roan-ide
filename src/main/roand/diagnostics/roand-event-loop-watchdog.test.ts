import { afterEach, describe, expect, it, vi } from 'vitest'
import { ROAND_EVENT_LOOP_WATCHDOG_WORKER_SOURCE } from './roand-event-loop-watchdog'

describe('roand event loop watchdog', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('timestamps the stall line like every other roand.log line', () => {
    vi.useFakeTimers({ now: new Date('2026-12-09T18:59:17.169Z') })
    const lines: string[] = []
    const workerModules: Record<string, unknown> = {
      'node:worker_threads': {
        // The beat never advances, as when roand's main thread is blocked.
        workerData: {
          beat: new SharedArrayBuffer(4),
          checkIntervalMs: 5_000,
          warnAfterMs: 30_000,
          exitAfterMs: null
        },
        parentPort: { postMessage: () => {} }
      },
      'node:fs': { writeSync: (_fd: number, line: string) => lines.push(line) }
    }
    new Function('require', ROAND_EVENT_LOOP_WATCHDOG_WORKER_SOURCE)(
      (id: string) => workerModules[id]
    )
    vi.advanceTimersByTime(30_000)
    expect(lines).toEqual([
      '2026-12-09T18:59:47.169Z [roand] event loop blocked for 30s; requests are not being answered\n'
    ])
  })
})
