import { randomUUID } from 'node:crypto'
import type { ControllerMessage, ControllerView } from '../../../shared/roan/controller'
import {
  ControllerError,
  type ControllerMcp,
  type Brief,
  type Connection,
  type Data,
  type Seat,
  type Takeover
} from './mcp.ts'
import { claude, type Generate, type Model } from './planner.ts'

type Lease = { session_id: string; sequence: number }
export type SavedSession = {
  connection: Connection
  lease: Lease
  minutes: number
  model: Model
  messages: ControllerMessage[]
  initial?: Pick<Takeover, 'previous_handover' | 'inbox' | 'merge_requests'>
}
export type ControllerOptions = {
  mcp: ControllerMcp
  generate: Generate
  language: () => string
  blocked: () => string
  changed: () => void
  restored?: SavedSession
}

export const minute = 60_000

export class ControllerState {
  readonly options: ControllerOptions
  readonly mcp: ControllerMcp
  seat?: Seat
  lease?: Lease
  brief?: Brief
  model: Model = claude
  messages: ControllerMessage[] = []
  issue?: ControllerView['issue']
  minutes = 15
  due = 0
  initial?: Pick<Takeover, 'previous_handover' | 'inbox' | 'merge_requests'>

  constructor(options: ControllerOptions) {
    this.options = options
    this.mcp = options.mcp
    if (options.restored) {
      const { lease, messages, model, minutes } = options.restored
      this.lease = lease
      this.messages = messages.map((line) => ({ ...line, id: line.id ?? randomUUID() }))
      this.initial = options.restored.initial
      this.model = model
      this.minutes = minutes
    }
  }

  save(): SavedSession | undefined {
    if (!this.lease || !this.mcp.connection) {
      return
    }
    return {
      connection: this.mcp.connection,
      lease: this.lease,
      minutes: this.minutes,
      model: this.model,
      initial: this.initial,
      messages: this.messages
    }
  }

  view(paused: boolean, busy: boolean): ControllerView {
    const owner = this.seat?.controller
    return {
      state: this.seat ? (this.seat.enabled ? this.seat.state : 'disabled') : 'unknown',
      mine: !!this.lease && !paused,
      sequence: this.seat?.sequence ?? 0,
      busy,
      minutes: this.minutes,
      issue: paused ? 'paused' : this.issue,
      member: owner?.member?.name,
      client: owner?.client_type,
      model: this.lease ? this.model : owner?.model,
      seen: owner?.last_seen_at,
      deadline: owner?.deadline,
      note: this.initial?.previous_handover?.note ?? this.brief?.last_handover?.note,
      next: this.brief?.next_check,
      goal: this.brief?.goal,
      awaiting: this.brief?.awaiting_user,
      messages: this.messages.slice()
    }
  }

  forget(): void {
    this.lease = undefined
    this.initial = undefined
    this.due = 0
  }

  accept(seat: Seat): void {
    if (!seat.enabled) {
      throw new ControllerError('CONTROLLER_DISABLED')
    }
    if (
      this.lease &&
      (seat.state !== 'active' ||
        seat.sequence !== this.lease.sequence ||
        seat.controller?.session_id !== this.lease.session_id)
    ) {
      throw new ControllerError('CONTROLLER_STALE', seat)
    }
    this.seat = seat
  }

  async write(changes: Data, signal: AbortSignal, handover = false): Promise<void> {
    signal.throwIfAborted()
    if (!this.lease || !this.brief) {
      throw new ControllerError('CONTROLLER_STALE')
    }
    this.brief = await this.mcp.call(
      'update_project_brief',
      {
        ...this.lease,
        version: this.brief.version,
        changes: { ...changes, next_check: handover ? '' : new Date(this.due).toISOString() }
      },
      signal
    )
  }

  say(role: ControllerMessage['role'], text: string): void {
    this.messages.push({ id: randomUUID(), role, text, at: Date.now() })
    this.options.changed()
  }
}
