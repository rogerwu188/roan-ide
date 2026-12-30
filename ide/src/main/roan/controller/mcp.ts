export type Data = Record<string, unknown>
export type Brief = {
  version: number
  goal: string
  in_progress: { task_id?: string; note?: string; status?: string }[]
  awaiting_user: string
  next_check: string
  last_handover?: { note: string } | null
}
export type Seat = {
  enabled: boolean
  state: 'active' | 'expired' | 'handed_over' | 'vacant'
  sequence: number
  timeout_minutes: number
  controller: null | {
    member: { name: string }
    client_type: 'claude_desktop' | 'roan_ide' | 'pool'
    model: string
    session_id: string
    last_seen_at: string
    deadline: string
  }
}
export type Takeover = Seat & {
  brief: Brief
  previous_handover: Brief['last_handover']
  inbox: Data[]
  merge_requests: Data[]
}
type Tools = {
  get_controller: Seat
  take_controller: Takeover
  renew_controller: Seat
  get_project_brief: Brief
  update_project_brief: Brief
  controller_action: Data
  hand_over_controller: Seat
}

export class ControllerError extends Error {
  current?: Seat
  constructor(code: string, current?: Seat) {
    super(code)
    this.current = current
  }
}

export function record(value: unknown): value is Data {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function failure(raw: string, status: number): never {
  // MCP ToolError may prefix a JSON detail with a status and the tool name.
  const code = raw.match(/\b(?:CONTROLLER|BRIEF)_[A-Z_]+\b/)?.[0]
  let current: Seat | undefined
  if (code === 'CONTROLLER_STALE' || code === 'CONTROLLER_BUSY') {
    try {
      const data = JSON.parse(raw.slice(raw.indexOf('{'), raw.lastIndexOf('}') + 1))
      current = data.current ?? data.detail?.current
    } catch {
      // A truncated response is reconciled with get_controller.
    }
  }
  if (code) {
    throw new ControllerError(code, current)
  }
  if (status === 401 || status === 403) {
    throw new ControllerError('CONTROLLER_FORBIDDEN')
  }
  if (
    status === 404 ||
    status === 405 ||
    /unknown tool|tool .*not found|method not found|-32601/i.test(raw)
  ) {
    throw new ControllerError('CONTROLLER_DISABLED')
  }
  throw new ControllerError('CONNECTION')
}

export type Connection = { id: string; protocol: string }

export class ControllerMcp {
  private serial = 0
  private endpoint: string
  private key: string
  private project: string
  connection?: Connection

  constructor(base: string, key: string, project: string, connection?: Connection) {
    this.endpoint = new URL('/mcp', base).href
    this.key = key
    this.project = project
    this.connection = connection
  }

  clean(text: string): string {
    for (const secret of [this.key, this.connection?.id]) {
      if (secret) {
        text = text.replaceAll(secret, '[redacted]')
      }
    }
    return text.replace(/\b(?:ark_c_[\w-]+|Bearer\s+[\w.~-]+)/gi, '[redacted]')
  }

  private async rpc(method: string, params: Data, signal: AbortSignal): Promise<Data> {
    const id = ++this.serial
    const notify = method === 'notifications/initialized'
    const response = await fetch(this.endpoint, {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.any([signal, AbortSignal.timeout(20_000)]),
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream',
        Authorization: `Bearer ${this.key}`,
        ...(this.connection && {
          'Mcp-Session-Id': this.connection.id,
          'MCP-Protocol-Version': this.connection.protocol
        })
      },
      body: JSON.stringify({ jsonrpc: '2.0', ...(!notify && { id }), method, params })
    })
    signal.throwIfAborted()
    const text = await response.text()
    signal.throwIfAborted()
    if (!response.ok) {
      failure(this.clean(text), response.status)
    }
    if (notify) {
      return {}
    }
    const sid = response.headers.get('Mcp-Session-Id')
    if (method === 'initialize' && !sid) {
      throw new ControllerError('CONTROLLER_DISABLED')
    }
    const raw =
      text.startsWith('event:') || text.startsWith('data:')
        ? text
            .split(/\r?\n/)
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5))
            .at(-1)
        : text
    const envelope = JSON.parse(raw ?? '')
    if (envelope.error) {
      failure(this.clean(JSON.stringify(envelope.error)), response.status)
    }
    if (envelope.id !== id || !record(envelope.result)) {
      throw new ControllerError('CONNECTION')
    }
    if (method === 'initialize' && sid) {
      this.connection = { id: sid, protocol: String(envelope.result.protocolVersion) }
    }
    return envelope.result
  }

  async call<K extends keyof Tools>(name: K, args: Data, signal: AbortSignal): Promise<Tools[K]> {
    if (!this.connection) {
      await this.rpc(
        'initialize',
        {
          protocolVersion: '2025-06-18',
          capabilities: {},
          clientInfo: { name: 'ROAN IDE', version: '1' }
        },
        signal
      )
      try {
        await this.rpc('notifications/initialized', {}, signal)
      } catch (error) {
        this.connection = undefined
        throw error
      }
    }
    const result = await this.rpc(
      'tools/call',
      {
        name,
        arguments: { ...args, project: this.project }
      },
      signal
    )
    const content = Array.isArray(result.content) ? result.content[0]?.text : undefined
    if (result.isError) {
      failure(this.clean(String(content ?? JSON.stringify(result))), 200)
    }
    const data = result.structuredContent ?? JSON.parse(content)
    if (!record(data)) {
      throw new ControllerError('CONNECTION')
    }
    if (data.error_code) {
      failure(this.clean(JSON.stringify(data)), 200)
    }
    return JSON.parse(
      JSON.stringify(data, (_key, value) => (typeof value === 'string' ? this.clean(value) : value))
    )
  }
}
