import { expect, it, vi } from 'vitest'
import type { RoanTaskStreamUpdate } from '../../shared/roan/types'
import { olderEvents, watchEvents } from './roan-task-stream'

function sse(text: string) {
  const bytes = new TextEncoder().encode(text)
  return new Response(
    new ReadableStream({
      start(controller) {
        for (let offset = 0; offset < bytes.length; offset += 7) {
          controller.enqueue(bytes.slice(offset, offset + 7))
        }
        controller.close()
      }
    }),
    { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } }
  )
}

const row = (id: number) =>
  'id: ' +
  id +
  '\r\nevent: stdout\r\ndata: {"ts":"2026-12-01T00:00:00Z",\r\ndata: "payload":{"text":"树屋"}}\r\n\r\n'
const end = 'event: end\ndata: {}\n\n'

it('resumes after the last durable id even if a fallback snapshot jumped over a gap', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  try {
    const updates: RoanTaskStreamUpdate[] = []
    const cursors: number[] = []
    const run = watchEvents(
      async (suffix, _, cursor) => {
        if (suffix) return Response.json({ events: [{ id: cursors.length ? 20 : 5 }] })
        cursors.push(cursor!)
        return cursors.length === 1
          ? sse(
              ': ping\r\n\r\n' +
                row(5) +
                row(7) +
                'event: live\ndata: {"message_id":"a","text":"交"}\n\nid: 8'
            )
          : sse(row(7) + row(8) + row(20) + end)
      },
      new AbortController().signal,
      (update) => updates.push(update)
    )
    await vi.advanceTimersByTimeAsync(3100)
    await run
    expect(cursors).toEqual([5, 7])
    expect(updates.filter((u) => u.type === 'event').map((u) => u.event.payload)).toEqual([
      { text: '树屋' },
      { message_id: 'a', text: '交' },
      { text: '树屋' },
      { text: '树屋' }
    ])
    expect(updates.at(-1)).toEqual({ type: 'end' })
  } finally {
    vi.useRealTimers()
  }
})

it('stops instead of retrying a denied stream or exposing its previous snapshot', async () => {
  const updates: RoanTaskStreamUpdate[] = []
  await watchEvents(
    async (suffix) =>
      suffix ? Response.json({ events: [{ id: 42 }] }) : new Response(null, { status: 403 }),
    new AbortController().signal,
    (u) => updates.push(u)
  )
  expect(updates.at(-1)).toEqual({ type: 'forbidden' })
})

it('reads backwards through sparse global IDs and excludes the page boundary', async () => {
  const result = await olderEvents(
    async (_, __, cursor) =>
      sse(
        [2, 10, 7900, 8000]
          .filter((id) => id > cursor!)
          .map(row)
          .join('')
      ),
    8000,
    new AbortController().signal
  )
  expect(result.events?.map((e) => e.id)).toEqual([2, 10, 7900])
  expect(result.more).toBe(false)
})
