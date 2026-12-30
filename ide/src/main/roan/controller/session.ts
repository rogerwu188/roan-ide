import { randomUUID } from 'node:crypto'
import type { ControllerCommand, ControllerView } from '../../../shared/roan/controller'
import { ControllerError } from './mcp.ts'
import { claude } from './planner.ts'
import {
  ControllerState,
  minute,
  type ControllerOptions,
  type SavedSession
} from './controller-state.ts'
import { ControllerRound } from './controller-round.ts'

export type { SavedSession }

export class ControllerSession {
  private readonly state: ControllerState
  private readonly round: ControllerRound
  private timer?: ReturnType<typeof setTimeout>
  private running?: Promise<void>
  private paused = false
  private suspension = 0
  private abort = new AbortController()

  constructor(options: ControllerOptions) {
    this.state = new ControllerState(options)
    this.round = new ControllerRound(this.state)
    this.paused = Boolean(options.restored)
  }

  save(): SavedSession | undefined {
    return this.state.save()
  }

  view(): ControllerView {
    return this.state.view(this.paused, !!this.running)
  }

  suspend(): void {
    this.suspension++
    this.paused = true
    clearTimeout(this.timer)
    this.abort.abort()
    this.state.options.changed()
  }

  async resume(): Promise<void> {
    if (!this.paused) {
      return
    }
    const previous = this.suspension
    await this.running
    if (previous !== this.suspension || !this.paused) {
      return
    }
    this.abort = new AbortController()
    this.paused = false
    if (this.state.lease || this.state.seat) {
      await this.execute('resume')
    } else {
      this.state.options.changed()
    }
  }

  private arm(): void {
    clearTimeout(this.timer)
    if (!this.state.lease || this.paused || this.running) {
      return
    }
    const seat = this.state.seat
    const heartbeat = seat?.controller
      ? Date.parse(seat.controller.last_seen_at) + (seat.timeout_minutes * minute) / 3
      : 0
    const now = Date.now()
    const delay =
      this.state.issue === 'connection' || !Number.isFinite(heartbeat)
        ? 30_000
        : Math.max(1000, Math.min(this.state.due, heartbeat) - now)
    this.timer = setTimeout(() => {
      if (this.state.issue === 'connection') {
        void this.execute('resume')
      } else {
        void this.execute(Date.now() >= this.state.due ? 'check' : 'heartbeat')
      }
    }, delay)
  }

  async command(command: ControllerCommand): Promise<ControllerView> {
    if (command.kind !== 'view') {
      await this.execute(command)
    }
    return this.view()
  }

  private async execute(
    request: ControllerCommand | 'resume' | 'heartbeat' | 'check'
  ): Promise<void> {
    if (this.running || this.paused) {
      return
    }
    clearTimeout(this.timer)
    const signal = this.abort.signal
    this.running = this.run(typeof request === 'string' ? { kind: request } : request, signal)
      .catch(async (error: unknown) => {
        if (signal.aborted) {
          return
        }
        const code = error instanceof ControllerError ? error.message : 'CONNECTION'
        if (code === 'CONTROLLER_STALE' || code === 'CONTROLLER_BUSY') {
          this.state.forget()
          this.state.issue = code === 'CONTROLLER_STALE' ? 'stale' : 'busy'
          this.state.seat = error instanceof ControllerError ? error.current : undefined
          this.state.brief = undefined
          this.state.options.changed()
          try {
            if (!this.state.seat) {
              this.state.seat = await this.state.mcp.call('get_controller', {}, signal)
            }
            if (this.state.seat.enabled) {
              this.state.brief = await this.state.mcp.call('get_project_brief', {}, signal)
            }
          } catch {
            // Loss of the seat is final even if the read-only refresh fails.
          }
        } else if (code === 'CONTROLLER_DISABLED' || code === 'CONTROLLER_FORBIDDEN') {
          this.state.forget()
          this.state.seat = undefined
          this.state.brief = undefined
          this.state.messages = []
          if (code === 'CONTROLLER_DISABLED') {
            this.state.seat = {
              enabled: false,
              state: 'vacant',
              timeout_minutes: 0,
              sequence: 0,
              controller: null
            }
            this.state.issue = undefined
          } else {
            this.state.issue = 'access'
          }
        } else if (code === 'BRIEF_CONFLICT') {
          this.state.issue = 'conflict'
          this.state.brief = await this.state.mcp
            .call('get_project_brief', {}, signal)
            .catch(() => this.state.brief)
        } else if (code === 'MODEL') {
          this.state.issue = 'model'
        } else if (code.startsWith('BRIEF_')) {
          this.state.issue = 'brief'
        } else {
          this.state.issue = 'connection'
        }
      })
      .finally(() => {
        this.running = undefined
        this.arm()
        this.state.options.changed()
      })
    this.state.options.changed()
    await this.running
  }

  private async run(
    command: ControllerCommand | { kind: 'resume' | 'heartbeat' },
    signal: AbortSignal
  ): Promise<void> {
    if (command.kind === 'refresh' || command.kind === 'resume' || command.kind === 'take') {
      const previousIssue = this.state.issue
      const seat = await this.state.mcp.call('get_controller', {}, signal)
      this.state.accept(seat)
      this.state.issue =
        command.kind === 'refresh' && previousIssue === 'stale' ? 'stale' : undefined
      if (command.kind === 'take' && !this.state.lease) {
        this.state.issue = undefined
        if (seat.state === 'active' && command.confirmedSequence !== seat.sequence) {
          throw new ControllerError('CONTROLLER_BUSY', seat)
        }
        const session_id = randomUUID()
        const taken = await this.state.mcp.call(
          'take_controller',
          {
            session_id,
            client_type: 'roan_ide',
            model: claude,
            ...(seat.state === 'active' && { force: true, expected_sequence: seat.sequence })
          },
          signal
        )
        this.state.lease = { session_id, sequence: taken.sequence }
        this.state.accept(taken)
        this.state.model = claude
        this.state.messages = []
        this.state.brief = taken.brief
        this.state.initial = {
          previous_handover: taken.previous_handover,
          inbox: taken.inbox,
          merge_requests: taken.merge_requests
        }
        this.state.options.changed()
        return this.round.run('take', signal)
      }
      if (!this.state.lease || command.kind !== 'resume') {
        this.state.brief = await this.state.mcp.call('get_project_brief', {}, signal)
        return
      }
      return this.round.run('check', signal)
    }
    if (command.kind === 'interval') {
      if (!Number.isInteger(command.minutes) || command.minutes < 10 || command.minutes > 60) {
        return
      }
      this.state.minutes = command.minutes
      if (this.state.lease) {
        this.state.due = Date.now() + this.state.minutes * minute
        await this.state.write({}, signal)
      }
      return
    }
    if (!this.state.lease) {
      return
    }
    if (command.kind === 'heartbeat') {
      this.state.accept(await this.state.mcp.call('renew_controller', this.state.lease, signal))
    } else if (command.kind === 'check' || command.kind === 'handover') {
      await this.round.run(command.kind, signal)
    } else if (
      command.kind === 'message' &&
      typeof command.text === 'string' &&
      command.text.trim()
    ) {
      await this.round.run('message', signal, this.state.mcp.clean(command.text.trim()))
    }
  }
}
