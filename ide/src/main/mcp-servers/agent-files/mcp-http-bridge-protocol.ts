import type { McpServerConnection } from '../../../shared/mcp-servers/mcp-servers'
import {
  StreamableHTTPClientTransport,
  StreamableHTTPError
} from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import type { JSONRPCMessage } from '@modelcontextprotocol/sdk/types.js'
import { errnoCodeOrUnknown } from '../../../shared/errors/errno-code'

export type Connect = () => Promise<McpServerConnection>
export type HttpConnection = Extract<McpServerConnection, { url: string }>
export type UpstreamTransport = Pick<
  StreamableHTTPClientTransport,
  | 'onmessage'
  | 'onerror'
  | 'onclose'
  | 'start'
  | 'send'
  | 'terminateSession'
  | 'close'
  | 'setProtocolVersion'
> & { readonly sessionId?: string }

export const createHttpTransport = (connection: HttpConnection): UpstreamTransport =>
  new StreamableHTTPClientTransport(new URL(connection.url), {
    requestInit: { headers: connection.headers }
  })

/** A replayed handshake that gets no answer fails the message instead of holding every later one. */
export const HANDSHAKE_TIMEOUT_MS = 30_000
/** Bound best-effort DELETE session teardown so SIGTERM/SIGINT/EOF never hangs on a stalled server. */
export const TERMINATE_SESSION_TIMEOUT_MS = 2_000
export const RECONNECT_ID = 'roan-reconnect-'

/**
 * Rejects once `ms` have passed, until cancelled. Its rejection is already handled, so losing a
 * race to it never leaves an unhandled rejection behind.
 */
export function deadline(ms: number, message: string): { expired: Promise<never>; cancel(): void } {
  let timer: ReturnType<typeof setTimeout> | undefined
  const expired = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms)
  })
  void expired.catch(() => {})
  return { expired, cancel: () => clearTimeout(timer) }
}

async function terminateSessionWithTimeout(
  terminate: () => Promise<void>,
  timeoutMs: number
): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined
  try {
    await Promise.race([
      Promise.resolve()
        .then(terminate)
        .catch(() => {}),
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, timeoutMs)
        timer.unref?.()
      })
    ])
  } finally {
    clearTimeout(timer)
  }
}

export class UpstreamSessions {
  private readonly opening = new WeakMap<UpstreamTransport, Promise<void>>()
  private readonly ending = new WeakMap<UpstreamTransport, Promise<void>>()
  private readonly pending = new Set<Promise<void>>()

  constructor(private readonly current: () => UpstreamTransport | null) {}

  initialize(upstream: UpstreamTransport, message: JSONRPCMessage): Promise<void> {
    const sent = upstream.send(message)
    this.opening.set(upstream, sent)
    void sent.catch(() => {}).finally(() => this.opening.delete(upstream))
    return sent
  }

  // A failed replay can race shutdown. End the server session and close its transport only once.
  retire(upstream: UpstreamTransport, timeoutMs: number): Promise<void> {
    const existing = this.ending.get(upstream)
    if (existing) {
      return existing
    }
    const terminate = async (): Promise<void> => {
      // The initialize response can carry the session ID after shutdown has begun.
      if ('sessionId' in upstream && !upstream.sessionId) {
        await this.opening.get(upstream)?.catch(() => {})
      }
      if (upstream.sessionId && upstream.sessionId === this.current()?.sessionId) {
        return
      }
      await upstream.terminateSession()
    }
    const cleanup = terminateSessionWithTimeout(terminate, timeoutMs)
      .then(() => upstream.close())
      .catch(() => {})
      .finally(() => this.pending.delete(cleanup))
    this.ending.set(upstream, cleanup)
    this.pending.add(cleanup)
    return cleanup
  }

  async drain(): Promise<void> {
    await Promise.all(this.pending)
  }
}

export const waitForShutdown = (): Promise<void> =>
  new Promise((resolve) => {
    const done = (): void => {
      process.stdin.off('end', done).off('close', done)
      process.off('SIGINT', done).off('SIGTERM', done)
      resolve()
    }
    process.stdin.once('end', done).once('close', done)
    process.once('SIGINT', done).once('SIGTERM', done)
  })

/**
 * The server never ran the message: nothing listened (ROAN IDE restarted, so its relay moved), or it
 * refused the token or session before running anything.
 */
export function neverReachedServer(error: unknown): boolean {
  if (error instanceof StreamableHTTPError) {
    return error.code === 401 || error.code === 403 || error.code === 404
  }
  return error instanceof Error && errnoCodeOrUnknown(error.cause) === 'ECONNREFUSED'
}

export const isRequest = (
  message: JSONRPCMessage
): message is JSONRPCMessage & { id: string | number; method: string } =>
  'method' in message && 'id' in message
export const isInitialize = (message: JSONRPCMessage): boolean =>
  isRequest(message) && message.method === 'initialize'
export const isInitialized = (message: JSONRPCMessage): boolean =>
  'method' in message && !('id' in message) && message.method === 'notifications/initialized'
export const cancelledRequestId = (message: JSONRPCMessage): string | number | null => {
  if (!('method' in message) || 'id' in message || message.method !== 'notifications/cancelled') {
    return null
  }
  const id = message.params?.requestId
  return typeof id === 'string' || typeof id === 'number' ? id : null
}
