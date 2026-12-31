import { expect, it, vi } from 'vitest'
import { retryLiveStartup, temporarilyUnavailable } from './live-startup-retry'

it('still retries once if the first response took the full HTTP timeout', async () => {
  const now = vi.spyOn(Date, 'now').mockReturnValue(0)
  try {
    const start = vi.fn(async () => {
      now.mockReturnValue(20_000)
      return { status: 0 }
    })
    await retryLiveStartup(new AbortController().signal, start, temporarilyUnavailable)
    expect(start).toHaveBeenCalledTimes(2)
  } finally {
    now.mockRestore()
  }
})

it('never retries after the login changes during backoff', async () => {
  const owner = new AbortController()
  const start = vi.fn(async () => ({ status: 503 }))
  const pending = retryLiveStartup(owner.signal, start, temporarilyUnavailable)
  await Promise.resolve()
  owner.abort()
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
  expect(start).toHaveBeenCalledTimes(1)
})
