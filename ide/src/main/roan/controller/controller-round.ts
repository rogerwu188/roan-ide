import { createHash } from 'node:crypto'
import { ControllerError, record, type Data } from './mcp.ts'
import { type ControllerState, minute } from './controller-state.ts'
import {
  astra,
  briefChanges,
  checkedAction,
  claude,
  needsDecision,
  outOfQuota,
  parseReply,
  planPrompt,
  reviewPrompt,
  type Model,
  type Turn
} from './planner.ts'

export class ControllerRound {
  private readonly state: ControllerState

  constructor(state: ControllerState) {
    this.state = state
  }

  private async keepAlive(signal: AbortSignal): Promise<void> {
    const seat = this.state.seat
    if (!seat?.controller || !this.state.lease) {
      throw new ControllerError('CONTROLLER_STALE')
    }
    if (
      Date.now() >=
      Date.parse(seat.controller.last_seen_at) + (seat.timeout_minutes * minute) / 3
    ) {
      this.state.accept(await this.state.mcp.call('renew_controller', this.state.lease, signal))
    }
  }

  private action(action: string, args: Data, signal: AbortSignal): Promise<Data> {
    signal.throwIfAborted()
    if (!this.state.lease) {
      throw new ControllerError('CONTROLLER_STALE')
    }
    return this.state.mcp.call(
      'controller_action',
      { ...this.state.lease, action, arguments: args },
      signal
    )
  }

  private async generate(prompt: string, preferred: Model, signal: AbortSignal): Promise<Data> {
    signal.throwIfAborted()
    await this.keepAlive(signal)
    let model = preferred
    let output: string
    try {
      output = await this.state.options.generate(model, prompt, signal)
      if (!output.trim().startsWith('{') && outOfQuota(output)) {
        throw new ControllerError('QUOTA')
      }
    } catch (error) {
      signal.throwIfAborted()
      if (
        model !== claude ||
        !(error instanceof Error && (error.message === 'QUOTA' || outOfQuota(error.message)))
      ) {
        throw new ControllerError('MODEL')
      }
      model = astra
      if (this.state.model !== model) {
        this.state.model = model
        this.state.say('switch', model)
      }
      output = await this.state.options.generate(model, prompt, signal).catch(() => {
        throw new ControllerError('MODEL')
      })
    }
    signal.throwIfAborted()
    const reply = parseReply(this.state.mcp.clean(output))
    if (this.state.model !== model) {
      this.state.model = model
      this.state.say('switch', model)
    }
    return reply
  }

  private async defer(reason: string, signal: AbortSignal): Promise<void> {
    const pending = this.state.brief?.awaiting_user ?? ''
    const awaiting_user = pending.includes(reason)
      ? pending
      : [pending, reason].filter(Boolean).join('\n')
    await this.state.write({ awaiting_user }, signal)
  }

  async run(turn: Turn, signal: AbortSignal, user?: string): Promise<void> {
    if (!this.state.lease) {
      return
    }
    this.state.issue = undefined
    this.state.due = Date.now() + this.state.minutes * minute
    this.state.accept(await this.state.mcp.call('renew_controller', this.state.lease, signal))
    if (turn !== 'take') {
      this.state.brief = await this.state.mcp.call('get_project_brief', {}, signal)
    }
    const brief = this.state.brief
    if (!brief) {
      throw new ControllerError('BRIEF_INVALID')
    }
    if (user) {
      this.state.say('user', user)
      if (needsDecision(user)) {
        return this.defer(user, signal)
      }
    }
    const tasks = await this.action('list_tasks', { limit: 100 }, signal)
    const merges = await this.action('list_merge_requests', {}, signal)
    const requests = Array.isArray(merges.items) ? merges.items.filter(record) : []
    const results: Data[] = []
    const submitted = new Set<string>()
    for (let step = 0; step < 6; step++) {
      const prompt = planPrompt(this.state.options.language(), turn, {
        ...this.state.initial,
        brief,
        tasks,
        current_merge_requests: requests,
        conversation: this.state.messages.map(({ role, text, at }) => ({ role, text, at })),
        results,
        now: new Date().toISOString(),
        user
      })
      const reply = await this.generate(
        prompt,
        step === 0 && (turn === 'check' || turn === 'take') ? claude : this.state.model,
        signal
      )
      const message = typeof reply.message === 'string' ? reply.message.trim() : ''
      if (turn === 'take' && !step && !message) {
        const intro = await this.generate(
          `${prompt}\nExplain the proposed next steps in message before acting. Return no actions.`,
          this.state.model,
          signal
        )
        if (typeof intro.message !== 'string' || !intro.message.trim()) {
          throw new ControllerError('MODEL')
        }
        this.state.say('assistant', intro.message.trim())
      } else if (message && turn !== 'check') {
        this.state.say('assistant', message)
      }
      const actions = Array.isArray(reply.actions) ? reply.actions : []
      if (turn === 'handover' || !actions.length) {
        const note = typeof reply.note === 'string' ? reply.note.trim() : ''
        if (turn === 'handover' && !note) {
          throw new ControllerError('MODEL')
        }
        const changes = briefChanges(reply.changes, brief, user)
        const changed =
          submitted.size > 0 ||
          Object.keys(changes).some(
            (key) => JSON.stringify(changes[key]) !== JSON.stringify(Reflect.get(brief, key))
          )
        if (turn === 'check' && changed && message) {
          this.state.say('assistant', message.slice(0, 300))
        }
        this.state.due = Date.now() + this.state.minutes * minute
        await this.state.write(changes, signal, turn === 'handover')
        this.state.initial = undefined
        if (turn === 'handover') {
          this.state.seat = await this.state.mcp.call(
            'hand_over_controller',
            { ...this.state.lease, version: this.state.brief!.version, note },
            signal
          )
          this.state.forget()
          this.state.brief = await this.state.mcp.call('get_project_brief', {}, signal)
        }
        return
      }
      const batch = actions
        .map((action) => checkedAction(action, requests))
        .filter((item) => item !== undefined)
      const reason =
        record(reply.changes) &&
        typeof reply.changes.awaiting_user === 'string' &&
        reply.changes.awaiting_user.trim()
      if (reason && reason !== brief.awaiting_user) {
        return this.defer(reason, signal)
      }
      if (batch.length > 10 || batch.length !== actions.length) {
        const blocked = actions.find((action) => !checkedAction(action, requests))
        const details =
          record(blocked?.arguments) && typeof blocked.arguments.prompt === 'string'
            ? blocked.arguments.prompt.slice(0, 300)
            : ''
        return this.defer([this.state.options.blocked(), details].filter(Boolean).join(' '), signal)
      }
      const writes = batch.filter((item) => !item.action.startsWith('get_'))
      if (writes.length) {
        const review = await this.generate(
          reviewPrompt(this.state.options.language(), writes, brief, { ...tasks, user, requests }),
          this.state.model,
          signal
        )
        if (review.allowed !== true) {
          return this.defer(
            (typeof review.question === 'string' && review.question.trim()) ||
              this.state.options.blocked(),
            signal
          )
        }
      }
      for (const item of batch) {
        await this.keepAlive(signal)
        const args: Data = { ...item.arguments }
        if (!item.action.startsWith('get_')) {
          const key = createHash('sha256')
            .update(
              JSON.stringify([this.state.lease.sequence, item.action, Object.entries(args).sort()])
            )
            .digest('hex')
          if (submitted.has(key)) {
            throw new ControllerError('MODEL')
          }
          submitted.add(key)
          args.idempotency_key = key
        }
        try {
          results.push({ ...item, result: await this.action(item.action, args, signal) })
        } catch (error) {
          if (
            error instanceof ControllerError &&
            [
              'CONTROLLER_AUTO_REQUIRED',
              'CONTROLLER_SCOPE',
              'CONTROLLER_ACTION_FAILED',
              'CONTROLLER_TASK'
            ].includes(error.message)
          ) {
            return this.defer(this.state.options.blocked(), signal)
          }
          throw error
        }
      }
    }
    throw new ControllerError('MODEL')
  }
}
