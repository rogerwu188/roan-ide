import type { RoanTaskEvent } from '../../../../shared/roan/types'
import { object, records, time, type Data } from './task-progress'
import {
  TaskToolCalls,
  text,
  clean,
  content,
  identifier,
  failed,
  itemComplete,
  type Action
} from './task-tool-calls'

export type { Action, ActionKind } from './task-tool-calls'
type Base = { key: string; at: number }
export type Phase = Base & {
  type: 'phase'
  stage: 'fetch' | 'start' | 'setup' | 'thinking'
  detail: string
  failed?: boolean
  end?: number
}
export type Todo = { text: string; done: boolean; current: boolean }
export type Step =
  | Action
  | Phase
  | (Base & { type: 'message'; text: string; live: boolean })
  | (Base & { type: 'plan'; items: Todo[] })

// Normalize the worker's stdout envelopes. Never use raw stdout or reasoning as
// a fallback message. Tool results may arrive out of order for parallel calls.
export function taskTimeline(
  events: RoanTaskEvent[],
  finishedAt = 0,
  answer = '',
  stopped = false
): Step[] {
  const steps: Step[] = []
  const calls = new TaskToolCalls()
  const messages = new Map<string, Extract<Step, { type: 'message' }>>()
  let phase: Phase | undefined
  let plan: Extract<Step, { type: 'plan' }> | undefined
  let delta: Extract<Step, { type: 'message' }> | undefined
  let preview: Extract<Step, { type: 'message' }> | undefined
  let at = 0
  let prefix = ''
  let block = 0
  const base = () => ({ at, key: `${prefix}:${block++}` })

  function endPhase(only?: Phase['stage']) {
    if (only && phase?.stage !== only) {
      return
    }
    if (phase) {
      phase.end = at
    }
    phase = undefined
  }
  function startPhase(stage: Phase['stage'], detail = '', error = false) {
    if (!phase || phase.stage !== stage) {
      endPhase()
      phase = { ...base(), type: 'phase', stage, detail }
      steps.push(phase)
    }
    phase.detail = detail
    if (error) {
      phase.failed = true
      endPhase()
    }
  }
  function say(id: string, value: string, live = false, append = false) {
    if (!value) {
      return
    }
    endPhase()
    let previous = (id ? messages.get(id) : undefined) ?? (append ? delta : undefined)
    if (!id && !append && preview?.live && value.startsWith(preview.text)) {
      previous = preview
    }
    if (previous) {
      if (live && !previous.live) {
        return
      }
      previous.text = (append && !previous.live ? previous.text + value : value).slice(0, 65536)
      previous.live = live
      return
    }
    const row = { ...base(), type: 'message' as const, text: value.slice(0, 65536), live }
    steps.push(row)
    if (id) {
      messages.set(id, row)
    }
    preview = live ? row : undefined
    delta = append ? row : undefined
  }
  function updatePlan(list: unknown) {
    const items = records(list)
      .slice(0, 100)
      .map((item) => ({
        text: text(item.content ?? item.step ?? item.text ?? item.description).slice(0, 1000),
        done: item.completed === true || item.status === 'completed' || item.status === 'done',
        current: item.status === 'in_progress' || item.status === 'running'
      }))
      .filter((row) => row.text)
    if (!items.length) {
      return
    }
    endPhase()
    delta = undefined
    if (plan) {
      plan.items = items
    } else {
      plan = { ...base(), type: 'plan', items }
      steps.push(plan)
    }
  }
  function action(id: string, name: string, args: Data, index = 0) {
    endPhase()
    delta = undefined
    if (/^(todo_?write|write_todos|update_plan|plan|todo_list)$/i.test(name)) {
      updatePlan(args.todos ?? args.plan ?? args.items)
      return
    }
    const row = calls.start(id, name, args, index, base)
    if (row) {
      steps.push(row)
    }
  }
  function closeOpen(end: number, interrupted: boolean) {
    at = end
    endPhase()
    calls.close(end, interrupted)
    messages.clear()
    delta = preview = plan = undefined
  }

  for (const [index, event] of events.entries()) {
    const data = object(event.payload ?? event)
    const item = object(data.item ?? data.msg ?? data)
    const msg = object(data.message)
    const type = text(item.type ?? event.kind)
    const itemId = item === event ? undefined : (item.id ?? (event.payload ? data.id : undefined))
    const callId = identifier(item.tool_id ?? item.call_id ?? itemId)
    let id = callId || `event:${event.id ?? index}`
    const messageId = identifier(item.message_id ?? data.message_id ?? msg.id ?? itemId)
    at = time(event.ts ?? data.timestamp)
    block = 0
    prefix = event.kind === 'live' ? `live-${messageId}` : String(event.id ?? index)
    if (event.kind === 'live') {
      if (messageId) {
        say(messageId, text(data.text), true)
      }
      continue
    }
    if (event.kind === 'stderr' || data.thought === true || data.role === 'thought') {
      continue
    }
    if (event.kind === 'leased') {
      closeOpen(at, true)
      startPhase('fetch')
      continue
    }
    if (event.kind === 'prep') {
      const stage = text(data.stage)
      const detail = clean(
        text(data.text).replace(/^备料中：/, '') ||
          [stage, text(data.detail)].filter(Boolean).join(' ')
      )
      const setup = /依赖|环境|install|setup|deps/i.test(stage || detail)
      startPhase(
        setup ? 'setup' : /启动|launch|start/i.test(stage) ? 'start' : 'fetch',
        /^(准备|拉取代码|fetch|checkout|start|setup)$/.test(detail) ? '' : detail,
        !!data.error
      )
      continue
    }
    if (event.kind === 'started') {
      startPhase('start')
      continue
    }
    if (['finished', 'stopped', 'cancelled', 'retry'].includes(event.kind ?? '')) {
      closeOpen(at, event.kind !== 'finished' || failed(data))
      continue
    }
    if (type === 'assistant' || type === 'user') {
      const blocks = records(msg.content)
      const words = blocks
        .filter((b) => b.type === 'text')
        .map((b) => text(b.text))
        .join('\n\n')
      let said = false
      for (const block of blocks) {
        if (block.type === 'tool_result') {
          calls.result(text(block.tool_use_id), block, at)
        }
        if (type !== 'assistant') {
          continue
        }
        if (block.type === 'text' && !said) {
          say(messageId, words)
          said = true
        } else if (block.type === 'thinking' || block.type === 'redacted_thinking') {
          startPhase('thinking')
        } else if (block.type === 'tool_use') {
          action(text(block.id) || id, text(block.name), object(block.input))
        }
      }
      if (type === 'assistant' && typeof msg.content === 'string') {
        say(messageId, msg.content)
      }
      continue
    }
    const complete = itemComplete(item, data.type ?? event.kind)
    if (!callId && (type === 'command_execution' || type === 'file_change')) {
      id = calls.match(type, data.type, id, complete)
    }
    switch (type) {
      case 'agent_message':
      case 'assistant_message':
        say(messageId, text(item.text ?? item.message))
        break
      case 'message':
        if (
          data.role === 'assistant' ||
          (!data.role && messageId && messages.get(messageId)?.live)
        ) {
          say(messageId, content(data.content ?? data.text), false, data.delta === true)
        }
        break
      case 'thinking':
      case 'reasoning':
      case 'agent_reasoning':
        startPhase('thinking')
        if (complete) {
          endPhase()
        }
        break
      case 'stream_event': {
        const event = object(data.event)
        const block = object(event.content_block)
        if (event.type === 'content_block_start' && block.type === 'thinking') {
          startPhase('thinking')
        }
        if (event.type === 'content_block_stop') {
          endPhase('thinking')
        }
        break
      }
      case 'tool_use':
        action(id, text(item.tool_name ?? item.name), object(item.parameters ?? item.input))
        break
      case 'tool_result':
        calls.result(text(item.tool_use_id) || id, item, at)
        break
      case 'exec_command_begin':
      case 'exec_command_end':
      case 'command_execution':
        action(id, 'command', item)
        calls.result(id, item, at, complete || type === 'exec_command_end')
        break
      case 'file_change':
        records(item.changes).forEach((change, i) =>
          action(id, text(change.kind) || 'edit', change, i)
        )
        calls.result(id, item, at, complete)
        break
      case 'web_search':
        action(id, 'search', item)
        calls.result(id, item, at, complete)
        break
      case 'mcp_tool_call':
      case 'function_call':
        action(
          id,
          [item.server, item.tool ?? item.name].filter(Boolean).join(' · '),
          object(item.arguments)
        )
        calls.result(id, item, at, complete)
        break
      case 'todo_list':
      case 'update_plan':
      case 'plan_update':
      case 'plan':
        updatePlan(item.items ?? item.plan ?? item.steps)
        break
      case 'turn.completed':
      case 'turn.failed':
      case 'result':
        closeOpen(at, type === 'turn.failed' || failed(data))
        break
    }
  }
  if (finishedAt) {
    closeOpen(finishedAt, stopped)
  }
  const last = steps.at(-1)
  if (last?.type === 'message' && answer && last.text.trim() === answer.trim()) {
    steps.pop()
  }
  return steps
}
