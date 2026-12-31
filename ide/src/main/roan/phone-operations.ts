type PhoneAction =
  | { type: 'remote.message'; text: string }
  | { type: 'remote.approval'; requestId: string; decision: 'allow' | 'deny' }

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function action(data: Record<string, unknown>): PhoneAction | null {
  const { type, text, requestId, decision } = data
  if (
    type === 'remote.message' &&
    typeof text === 'string' &&
    text.trim() &&
    text.length <= 32000
  ) {
    return { type, text }
  }
  if (
    type === 'remote.approval' &&
    typeof requestId === 'string' &&
    (decision === 'allow' || decision === 'deny')
  ) {
    return { type, requestId, decision }
  }
  return null
}

export class PhoneOperations {
  private readonly seen = new Map<string, number>()
  private readonly pending = new Set<string>()
  private readonly running = new Set<string>()
  constructor(readonly sessionId: string) {}

  acknowledgements(): string[] {
    return Array.from(this.pending).slice(0, 64)
  }

  confirmed(ids: string[]): void {
    for (const id of ids) this.pending.delete(id)
    for (const [id, expiry] of this.seen) {
      if (expiry <= Date.now()) this.seen.delete(id)
    }
  }

  async receive(frame: unknown, deliver: (value: PhoneAction, id: string) => Promise<boolean>) {
    if (!record(frame) || frame.dir !== 'ctl' || !record(frame.data)) return
    const { id, sessionId, expiresAt } = frame.data
    if (
      typeof id !== 'string' ||
      !/^[a-zA-Z0-9_-]{1,128}$/.test(id) ||
      this.sessionId !== sessionId ||
      typeof expiresAt !== 'string'
    )
      return
    const expiry = Date.parse(expiresAt)
    if (!(expiry > Date.now()) || this.running.has(id)) return
    if (this.seen.has(id)) {
      this.pending.add(id)
      return
    }
    const value = action(frame.data)
    if (!value) return
    this.running.add(id)
    try {
      if (await deliver(value, id)) {
        this.seen.set(id, expiry)
        this.pending.add(id)
      }
    } finally {
      this.running.delete(id)
    }
  }
}
