import { quotaResponse } from '../../../shared/roan/member-quota.ts'
import { LiveInputs, pendingTurn } from './live-turn.ts'
import { channelHttp, QuotaPostRefusal } from './channel-http.ts'
import {
  liveChannelUrl,
  parseLiveFrame,
  record,
  type LiveFrame,
  type LiveHandlers,
  type LiveSetup
} from './live-protocol.ts'

const keepAliveMs = 20_000
type Input = { line: string; turn: boolean }
type HeaderWebSocket = new (url: URL, init: { headers: Record<string, string> }) => WebSocket

// Sequence numbers belong to the conversation. A socket, an HTTP request and a worker lease
// can all disappear without changing the two cursors or the bytes of unacknowledged inputs.
export function liveChannel(setup: LiveSetup, handlers: LiveHandlers) {
  const url = liveChannelUrl(setup.baseUrl, setup.id, setup.channel)
  const headers = {
    Authorization: `Bearer ${setup.key}`,
    ...(setup.language ? { 'X-AR-Lang': setup.language } : {})
  }
  const inputs = new LiveInputs()
  const { pending, acknowledge } = inputs
  const queue: Input[] = []
  const lifetime = new AbortController()
  let socket: WebSocket | undefined
  let retry: NodeJS.Timeout | undefined
  let deadline: NodeJS.Timeout | undefined
  let lastSeq = 0
  let ready = false
  let handshakeAllowed = false
  let busy = false
  let awaiting: ReturnType<typeof pendingTurn>
  let polling = false
  let posting = false
  let ackNeeded = false
  let failures = 0
  let lastReceived = Date.now()
  const { signal } = lifetime

  function close() {
    if (signal.aborted) {
      return
    }
    lifetime.abort()
    clearTimeout(retry)
    clearTimeout(deadline)
    clearInterval(heartbeat)
    socket?.close()
  }

  function frame(seq = 0, data?: string) {
    return JSON.stringify({ seq, ack: lastSeq, dir: seq ? 'in' : 'ctl', data: data ?? {} })
  }

  function flush() {
    if (signal.aborted) {
      return
    }
    const ws = socket?.readyState === WebSocket.OPEN ? socket : undefined
    if (!ws && !polling) {
      return
    }
    if (ready) {
      while (queue.length) {
        // A second turn can arrive in the interval between result and idle.
        // A held turn must not block replies or an interrupt for the active turn.
        const index = busy ? queue.findIndex((item) => !item.turn) : 0
        if (index === -1) {
          break
        }
        const next = queue.splice(index, 1)[0]!
        if (next.turn) {
          busy = true
          awaiting = pendingTurn(setup, inputs.sent + 1, next.line)
          handlers.startTurn(awaiting?.userMessageUuid)
        }
        pending.set(++inputs.sent, next.line)
      }
      if (ws) {
        inputs.send(ws, frame, awaiting?.seq)
      }
    }
    if (ws && ackNeeded) {
      ws.send(frame())
      ackNeeded = false
    }
    if (polling && !posting && (ackNeeded || (ready && pending.size))) {
      void post()
    }
  }

  function enqueue(line: string, turn: boolean) {
    const bytes = Buffer.byteLength(line)
    inputs.buffered += bytes
    if (
      bytes > 4 * 1024 * 1024 ||
      inputs.buffered > 32 * 1024 * 1024 ||
      pending.size + queue.length >= 4096
    ) {
      throw new Error('Live channel input limit exceeded')
    }
    queue.push({ line, turn })
    flush()
  }

  function refuseTurn(seq: number, reason: string, quota: boolean) {
    const rejection = awaiting?.reject(seq, reason, quota)
    if (!rejection) {
      return false
    }
    awaiting = undefined
    busy = false
    handlers.output(JSON.stringify(rejection))
    handlers.state('idle')
    return true
  }

  function refuseQuota(seq: number, reason: string) {
    // A POST can finish after a poll has already settled the turn. Never put
    // the refused input back on the wire, even when its listener is gone.
    if (!inputs.refuse(seq)) {
      return
    }
    const message = reason.replaceAll(setup.key, '[redacted]')
    if (!refuseTurn(seq, message, true)) {
      handlers.diagnostic(message)
    }
  }

  // false means the peer must replay from the last contiguous frame.
  function receive({ seq, ack, dir, data }: LiveFrame): boolean {
    lastReceived = Date.now()
    acknowledge(ack)
    if (seq === 0) {
      if (dir === 'err' && typeof data === 'string' && awaiting?.seq === ack + 1) {
        refuseQuota(ack + 1, data)
      }
      return true
    }
    ackNeeded = true
    if (seq <= lastSeq) {
      return true
    }
    if (seq !== lastSeq + 1) {
      return false
    }
    if (dir === 'out' && typeof data === 'string') {
      if (awaiting?.accepted(data)) {
        awaiting = undefined
      }
      handlers.output(data)
    } else if (dir === 'err') {
      const quota = quotaResponse(402, data, setup.language)
      const reason = quota ?? (typeof data === 'string' ? data : '')
      if (
        !reason ||
        !refuseTurn(ack, quota ? reason.replaceAll(setup.key, '[redacted]') : reason, !!quota)
      ) {
        handlers.diagnostic(reason)
      }
    } else if (dir === 'ctl' && record(data) && typeof data.state === 'string') {
      const { state, reason } = data
      if (state === 'ready') {
        handshakeAllowed = true
      }
      ready = handshakeAllowed && (state === 'ready' || state === 'idle')
      if (state === 'idle' || state === 'moved' || state === 'queued' || state === 'starting') {
        awaiting = undefined
      }
      if (state === 'idle') {
        busy = false
      }
      handlers.state(
        state,
        typeof reason === 'string' ? reason : undefined,
        inputs.sent > 0 && ack === inputs.sent && queue.length === 0
      )
      if (state === 'ended') {
        handlers.end(typeof reason === 'string' ? reason : undefined, true)
      }
    } else {
      throw new Error('Invalid live record')
    }
    lastSeq = seq
    failures = 0
    return true
  }

  const { http, delay, pollFrames } = channelHttp(
    url,
    headers,
    signal,
    acknowledge,
    handlers.end,
    setup.language
  )

  // Serialize POSTs independently of the outstanding GET. A lost POST response reuses the
  // original number. A concurrently completed GET can have acknowledged the same frame.
  async function post() {
    posting = true
    let errors = 0
    try {
      while (!signal.aborted && (ackNeeded || (ready && pending.size))) {
        const head = ready ? pending.entries().next().value : undefined
        ackNeeded = false
        try {
          await http({ body: head ? frame(...head) : frame() })
          if (head && pending.has(head[0])) {
            throw new Error('Live frame unconfirmed')
          }
          errors = 0
        } catch (error) {
          if (signal.aborted) {
            return
          }
          if (error instanceof QuotaPostRefusal) {
            if (head) {
              refuseQuota(head[0], error.message)
              flush()
            }
            continue
          }
          if (++errors > 10) {
            return handlers.end('Live channel disconnected')
          }
          ackNeeded = true
          await delay(errors)
        }
      }
    } finally {
      posting = false
    }
  }

  function poll() {
    polling = true
    flush()
    return pollFrames(() => lastSeq, receive, flush)
  }

  function connect() {
    if (signal.aborted) {
      return
    }
    const target = new URL(url)
    target.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
    target.searchParams.set('last_seq', String(lastSeq))
    let opened = false
    let ws: WebSocket
    try {
      // Node's WebSocket accepts request headers. The DOM type only knows subprotocols.
      ws = new (WebSocket as unknown as HeaderWebSocket)(target, { headers })
    } catch {
      void poll()
      return
    }
    socket = ws
    deadline = setTimeout(() => ws.close(), 15000)
    ws.onopen = () => {
      clearTimeout(deadline)
      opened = true
      lastReceived = Date.now()
      inputs.socketThrough = 0
      flush()
    }
    ws.onmessage = ({ data }) => {
      if (signal.aborted || socket !== ws || ws.readyState !== WebSocket.OPEN) {
        return
      }
      try {
        if (typeof data !== 'string') {
          throw new Error('Invalid message')
        }
        const continuous = receive(parseLiveFrame(JSON.parse(data)))
        flush()
        if (!continuous) {
          ws.close()
        }
      } catch {
        handlers.end('Invalid live channel response')
      }
    }
    ws.onclose = () => {
      clearTimeout(deadline)
      socket = undefined
      if (signal.aborted) {
        return
      }
      if (!opened || ++failures >= 2) {
        void poll()
      } else {
        retry = setTimeout(connect, 150)
      }
    }
  }

  const heartbeat = setInterval(() => {
    if (socket && Date.now() - lastReceived > 2 * keepAliveMs) {
      socket.close()
    }
    ackNeeded = true
    flush()
  }, keepAliveMs)
  connect()
  return { enqueue, close }
}
