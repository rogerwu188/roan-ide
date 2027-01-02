import { createHash } from 'node:crypto'
import { afterEach, expect, it, vi } from 'vitest'
import { downloadBytes, DownloadMismatch, receiveFile } from './roan-range-download'

const data = Buffer.alloc(1024 * 1024)
for (let i = 0; i < data.length; i++) {
  data[i] = i % 251
}
const source = {
  url: 'https://store.invalid/first',
  size: data.length,
  sha256: createHash('sha256').update(data).digest('hex')
}

afterEach(() => {
  vi.unstubAllGlobals()
})

it('keeps disjoint completed bytes when one stream breaks and its signature then expires', async () => {
  const received: number[][] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const range = new Headers(init.headers).get('range')!
    const [, from, to] = /^bytes=(\d+)-(\d+)$/.exec(range)!.map(Number)
    if (from === 1234 && url === source.url) {
      return new Response(null, { status: 403 })
    }
    const end = from === 0 ? 1234 : to + 1
    received.push([from, end])
    return new Response(data.subarray(from, end), {
      status: 206,
      headers: { 'Content-Range': `bytes ${from}-${to}/1048576` }
    })
  })
  const bytes = await downloadBytes(
    { ...source, refresh: async () => 'https://store.invalid/next' },
    data.length
  )
  expect(Buffer.from(bytes).equals(data)).toBe(true)
  expect(received.sort((a, b) => a[0] - b[0])).toEqual([
    [0, 1234],
    [1234, 262144],
    [262144, 524288],
    [524288, 786432],
    [786432, 1048576]
  ])
})

it('rejects a shifted range before accepting bytes and accepts an unsplit response', async () => {
  vi.stubGlobal(
    'fetch',
    async () =>
      new Response(data.subarray(1, 262145), {
        status: 206,
        headers: { 'Content-Range': 'bytes 1-262144/1048576' }
      })
  )
  await expect(downloadBytes(source, data.length)).rejects.toThrow(DownloadMismatch)
  vi.stubGlobal('fetch', async () => new Response(data))
  expect(Buffer.from(await downloadBytes(source, data.length)).equals(data)).toBe(true)
})

it('falls back to a plain GET after a range refusal and still verifies the file', async () => {
  const requests: (string | null)[] = []
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    const range = new Headers(init.headers).get('range')
    requests.push(range)
    return range ? new Response(null, { status: 416 }) : new Response(data)
  })
  expect(Buffer.from(await downloadBytes(source, data.length)).equals(data)).toBe(true)
  expect(requests).toEqual(['bytes=0-262143', null])
})

it('never combines parts from different objects when only an ETag is available', async () => {
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    const range = new Headers(init.headers).get('range')!
    const [, from, to] = /^bytes=(\d+)-(\d+)$/.exec(range)!.map(Number)
    return new Response(data.subarray(from, to + 1), {
      status: 206,
      headers: {
        'Content-Range': `bytes ${from}-${to}/1048576`,
        ETag: from === 0 ? '"first"' : '"changed"'
      }
    })
  })
  await expect(downloadBytes({ ...source, sha256: undefined }, data.length)).rejects.toThrow(
    DownloadMismatch
  )
})

it('lets a slow stream run past the idle deadline while bytes keep arriving', async () => {
  vi.useFakeTimers()
  try {
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        setTimeout(() => controller.enqueue(Uint8Array.of(1)), 20_000)
        setTimeout(() => controller.enqueue(Uint8Array.of(2)), 40_000)
        setTimeout(() => controller.close(), 60_000)
      }
    })
    let signal: AbortSignal | null | undefined
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
      signal = init.signal
      return new Response(stream)
    })
    const pending = downloadBytes({ url: source.url, size: 2 }, 2)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(await pending).toEqual(Uint8Array.of(1, 2))
    expect(signal?.aborted).toBe(false)
  } finally {
    vi.useRealTimers()
  }
})

it('excludes slow disk writes from network idle time and re-arms for the next read', async () => {
  vi.useFakeTimers()
  const parent = new AbortController()
  try {
    let signal: AbortSignal | null | undefined
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
      signal = init.signal
      return new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(Uint8Array.of(1))
            controller.enqueue(Uint8Array.of(2))
            signal?.addEventListener('abort', () => controller.error(signal?.reason))
          }
        })
      )
    })
    const written: number[] = []
    const pending = receiveFile(
      { url: source.url, size: 3, signal: parent.signal },
      async (_, bytes) => {
        await new Promise((resolve) => setTimeout(resolve, 32_000))
        written.push(...bytes)
      }
    )
    const settled = pending.catch((error: unknown) => error)
    await vi.advanceTimersByTimeAsync(64_000)
    const afterWrites = signal?.aborted
    await vi.advanceTimersByTimeAsync(30_000)
    const afterIdle = signal?.aborted
    parent.abort()
    await settled
    expect(afterWrites).toBe(false)
    expect(written).toEqual([1, 2])
    expect(afterIdle).toBe(true)
  } finally {
    parent.abort()
    vi.useRealTimers()
  }
})
