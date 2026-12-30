import type {
  RoanTaskEvent,
  RoanTaskEventsResponse,
  RoanTaskStreamUpdate
} from '../../shared/roan/types'

type Request = (suffix: string, signal: AbortSignal, after?: number) => Promise<Response>
type Receive = (event: RoanTaskEvent) => boolean | void
const page = 200
const retryMs = 3000

class Forbidden extends Error {}

function check(response: Response): void {
  if (response.ok) return
  void response.body?.cancel().catch(() => {})
  if (response.status === 403 || response.status === 401) throw new Forbidden()
  throw new Error('Task events unavailable')
}

// Bound large tool results before sending them across the Electron bridge.
function compact(event: RoanTaskEvent): RoanTaskEvent {
  const json = JSON.stringify(event, (_, value) =>
    typeof value === 'string' && value.length > 16384
      ? value.slice(0, 12288) + '\n…\n' + value.slice(-4096)
      : value
  )
  if (json.length <= 65536) return JSON.parse(json)
  return { id: event.id, ts: event.ts, kind: 'oversized' }
}

function frame(text: string): RoanTaskEvent | undefined {
  let kind = 'message'
  let id: number | undefined
  const data: string[] = []
  for (const line of text.split(/\r?\n/)) {
    const colon = line.indexOf(':')
    if (colon <= 0) continue
    const value = line.slice(colon + 1).replace(/^ /, '')
    switch (line.slice(0, colon)) {
      case 'id':
        if (/^\d+$/.test(value)) id = Number(value)
        break
      case 'event':
        kind = value
        break
      case 'data':
        data.push(value)
        break
    }
  }
  if (kind === 'end') return { kind }
  if (!data.length) return
  try {
    const body = JSON.parse(data.join('\n'))
    return compact({ kind, id, ts: body.ts, payload: body.payload ?? body })
  } catch {
    return
  }
}

// Read complete UTF-8 frames only. Returning false also closes a finite history replay.
async function stream(
  request: Request,
  after: number,
  signal: AbortSignal,
  receive: Receive,
  connected?: () => void
): Promise<boolean> {
  const timeout = new AbortController()
  const combined = AbortSignal.any([signal, timeout.signal])
  let timer = setTimeout(() => timeout.abort(), 10_000)
  try {
    const response = await request('', combined, after)
    check(response)
    if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
      throw new Error('Expected a task event stream')
    }
    connected?.()
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    while (!combined.aborted) {
      clearTimeout(timer)
      timer = setTimeout(() => timeout.abort(), 40_000)
      const chunk = await reader.read()
      if (chunk.done) break
      buffer += decoder.decode(chunk.value, { stream: true })
      const frames = buffer.split(/\r?\n\r?\n/)
      buffer = frames.pop()!
      if (buffer.length > 4_194_304) throw new Error('Oversized task event')
      for (const raw of frames) {
        if (combined.aborted) return false
        const event = frame(raw)
        if (event?.kind === 'end') return true
        if (event && receive(event) === false) return true
      }
    }
    return false
  } finally {
    clearTimeout(timer)
    timeout.abort()
  }
}

// IDs are global and sparse. The server has no "before" endpoint. Replay from a
// widening lower bound until the requested page is full or we reach the start.
export async function olderEvents(
  request: Request,
  before: number,
  signal: AbortSignal
): Promise<RoanTaskEventsResponse> {
  try {
    for (let span = 1000; !signal.aborted; span *= 16) {
      const after = Math.max(0, before - span)
      const events: RoanTaskEvent[] = []
      const reached = await stream(request, after, signal, (event) => {
        const id = Number(event.id)
        if (id >= before) return false
        if (!id || event.kind === 'live') return true
        events.push(event)
        if (events.length > page + 1) events.shift()
        return true
      })
      if (!reached || signal.aborted) break
      if (events.length > page || !after) {
        return { ok: true, events: events.slice(-page), more: events.length > page }
      }
    }
  } catch (error) {
    if (error instanceof Forbidden) return { ok: false, forbidden: true }
  }
  return { ok: false }
}

export async function watchEvents(
  request: Request,
  signal: AbortSignal,
  send: (update: RoanTaskStreamUpdate) => void
): Promise<void> {
  let cursor = 0
  let polling: AbortController | undefined
  let pollTimer: ReturnType<typeof setTimeout> | undefined
  const stopPolling = () => {
    clearTimeout(pollTimer)
    polling?.abort()
    polling = undefined
  }
  async function recent(parent: AbortSignal, initial: boolean) {
    const response = await request(
      '/recent?limit=200',
      AbortSignal.any([parent, AbortSignal.timeout(10_000)])
    )
    check(response)
    const body = await response.json()
    if (parent.aborted) return
    if (!Array.isArray(body.events)) throw new Error('Missing task events')
    const events = body.events.slice(-page).map(compact)
    // Poll snapshots can jump over a gap. Only advance the durable cursor on SSE replay.
    if (initial)
      cursor = Number(events.findLast((e: RoanTaskEvent) => e.id && e.kind !== 'live')?.id) || 0
    send({ type: 'snapshot', events })
  }
  const denied = new AbortController()
  const active = AbortSignal.any([signal, denied.signal])
  function forbid() {
    if (!active.aborted) send({ type: 'forbidden' })
    denied.abort()
  }
  async function poll(parent: AbortSignal) {
    try {
      await recent(parent, false)
    } catch (error) {
      if (!parent.aborted && error instanceof Forbidden) forbid()
    }
    if (!parent.aborted) pollTimer = setTimeout(() => void poll(parent), retryMs)
  }
  try {
    try {
      await recent(active, true)
    } catch (error) {
      if (error instanceof Forbidden) return forbid()
    }
    while (!active.aborted) {
      try {
        const ended = await stream(
          request,
          cursor,
          active,
          (event) => {
            const id = Number(event.id)
            if (event.kind !== 'live' && id) {
              if (id <= cursor) return
              cursor = id
            }
            send({ type: 'event', event })
          },
          stopPolling
        )
        if (ended) {
          if (!active.aborted) send({ type: 'end' })
          return
        }
      } catch (error) {
        if (error instanceof Forbidden) return forbid()
      }
      if (active.aborted) return
      if (!polling) {
        polling = new AbortController()
        void poll(AbortSignal.any([active, polling.signal]))
      }
      await new Promise<void>((resolve) => {
        const timer = setTimeout(done, retryMs)
        function done() {
          clearTimeout(timer)
          active.removeEventListener('abort', done)
          resolve()
        }
        active.addEventListener('abort', done, { once: true })
      })
    }
  } finally {
    stopPolling()
  }
}
