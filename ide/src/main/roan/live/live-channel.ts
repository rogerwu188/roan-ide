import { pendingTurn } from './live-turn.ts'
import { channelHttp } from './channel-http.ts'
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
  const headers = { Authorization: `Bearer ${setup.key}` }
  const pending = new Map<number, string>()
  const queue: Input[] = []
  const lifetime = new AbortController()
  let socket: WebSocket | undefined
  let retry: NodeJS.Timeout | undefined
  let deadline: NodeJS.Timeout | undefined
  let lastSeq = 0
  let sent = 0
  let socketThrough = 0
  let buffered = 0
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

  function acknowledge(ack: unknown) {
    if (typeof ack !== 'number' || !Number.isSafeInteger(ack) || ack < 0 || ack > sent) {
      throw new Error('Invalid live acknowledgement')
    }
    for (const [seq, line] of pending) {
      if (seq > ack) {
        break
      }
      buffered -= Buffer.byteLength(line)
      pending.delete(seq)
    }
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
          awaiting = pendingTurn(setup, sent + 1, next.line)
          handlers.startTurn(awaiting?.userMessageUuid)
        }
        pending.set(++sent, next.line)
      }
      if (ws && socketThrough < sent) {
        for (const [seq, line] of pending) {
          if (seq > socketThrough) {
            ws.send(frame(seq, line))
          }
        }
        socketThrough = sent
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
    buffered += bytes
    if (
      bytes > 4 * 1024 * 1024 ||
      buffered > 32 * 1024 * 1024 ||
      pending.size + queue.length >= 4096
    ) {
      throw new Error('Live channel input limit exceeded')
    }
    queue.push({ line, turn })
    flush()
  }

  // false means the peer must replay from the last contiguous frame.
  function receive({ seq, ack, dir, data }: LiveFrame): boolean {
    lastReceived = Date.now()
    acknowledge(ack)
    if (seq === 0) {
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
    } else if (dir === 'err' && typeof data === 'string') {
      const rejection = awaiting?.reject(ack, data)
      if (rejection) {
        // Rejected input is acknowledged but never reaches the worker. There will
        // be no result or idle frame. Complete this request through the normal UI.
        awaiting = undefined
        busy = false
        handlers.output(JSON.stringify(rejection))
        handlers.state('idle')
      } else {
        handlers.diagnostic(data)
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
        sent > 0 && ack === sent && queue.length === 0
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

  const { http, delay } = channelHttp(url, headers, signal, acknowledge, handlers.end)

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
        } catch {
          if (signal.aborted) {
            return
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

  async function poll() {
    polling = true
    flush()
    let errors = 0
    while (!signal.aborted) {
      try {
        const result = await http({ lastSeq })
        if (signal.aborted) {
          return
        }
        if (!Array.isArray(result.frames)) {
          throw new Error('Missing live frames')
        }
        let gap = false
        for (const raw of result.frames) {
          if (!receive(parseLiveFrame(raw))) {
            gap = true
            break
          }
          if (signal.aborted) {
            return
          }
        }
        flush()
        if (gap) {
          throw new Error('Live sequence gap')
        }
        errors = 0
      } catch {
        if (signal.aborted) {
          return
        }
        if (++errors > 10) {
          return handlers.end('Live channel disconnected')
        }
        await delay(errors)
      }
    }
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
      socketThrough = 0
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
