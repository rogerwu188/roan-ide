import { stripAnsiEscapeSequences } from '../../../../shared/terminal/protocol/escape/ansi-escape-sequences'
import { object, type Data } from './task-progress'

type Base = { key: string; at: number }
export type ActionKind = 'command' | 'read' | 'edit' | 'create' | 'delete' | 'search' | 'tool'
export type Action = Base & {
  type: 'action'
  kind: ActionKind
  title: string
  input: string
  output: string
  state: 'running' | 'done' | 'failed'
  end?: number
}

export function text(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

export function identifier(value: unknown): string {
  return typeof value === 'number' ? String(value) : text(value)
}

export function clean(value: string): string {
  const clipped = value.length > 12000 ? `${value.slice(0, 9000)}\n…\n${value.slice(-3000)}` : value
  return stripAnsiEscapeSequences(clipped).trim()
}

export function content(value: unknown): string {
  if (Array.isArray(value)) {
    return value.map((v) => text(v) || text(object(v).text)).join('\n')
  }
  return text(value) || text(object(value).message) || text(object(value).text)
}

function describe(name: string, input: Data): Pick<Action, 'kind' | 'title' | 'input'> {
  const tool = name.toLowerCase()
  const command = Array.isArray(input.command)
    ? input.command.join(' ')
    : text(input.command ?? input.cmd)
  const path = text(input.file_path ?? input.path ?? input.filePath ?? input.filename)
  const query = text(input.query ?? input.pattern ?? input.search_term ?? input.glob)
  let kind: ActionKind = 'tool'
  if (
    [
      'bash',
      'shell',
      'run_shell_command',
      'exec_command',
      'command_execution',
      'command',
      'shell_command'
    ].includes(tool)
  ) {
    kind = 'command'
  } else if (/^(read|read_file|read_many_files|open_file|view_file|cat)$/.test(tool)) {
    kind = 'read'
  } else if (/^(edit|multiedit|replace|edit_file|apply_patch|update|modify|patch)$/.test(tool)) {
    kind = 'edit'
  } else if (/^(write|write_file|create|create_file|add)$/.test(tool)) {
    kind = 'create'
  } else if (/^(delete|delete_file|remove)$/.test(tool)) {
    kind = 'delete'
  } else if (
    /^(grep|glob|search|search_file_content|web_?search|google_?search|google_web_search|search_files)$/.test(
      tool
    )
  ) {
    kind = 'search'
  }
  if (kind === 'command') {
    const label = tool === 'command' ? command : text(input.description) || command
    return { kind, title: clean(label).split('\n')[0].slice(0, 240), input: clean(command) }
  }
  const title =
    kind === 'search'
      ? query
      : kind === 'tool'
        ? name.replace(/^mcp__/, '').replaceAll('__', ' · ')
        : path.split(/[\\/]/).pop()
  return {
    kind,
    title: clean(title || name)
      .split('\n')[0]
      .slice(0, 240),
    input: clean(
      command ||
        (kind === 'read' ? path : Object.keys(input).length ? JSON.stringify(input, null, 2) : '')
    )
  }
}

export function failed(data: Data) {
  return !!(
    data.is_error ||
    data.error ||
    data.status === 'error' ||
    data.status === 'failed' ||
    data.success === false ||
    (typeof data.exit_code === 'number' && data.exit_code !== 0)
  )
}

export function itemComplete(item: Data, stage: unknown) {
  return (
    stage === 'item.completed' ||
    item.status === 'completed' ||
    failed(item) ||
    (item.type === 'command_execution' &&
      stage !== 'item.started' &&
      typeof item.exit_code === 'number')
  )
}

export class TaskToolCalls {
  private calls = new Map<string, Action[]>()
  private pending = new Map<string, string[]>()

  // Transport IDs identify frames. Older Codex items need separate stacks for each kind.
  match(type: string, stage: unknown, fallback: string, complete: boolean) {
    const stack = this.pending.get(type) ?? []
    if (complete) {
      return stack.pop() ?? fallback
    }
    const active = stack.at(-1)
    if (stage === 'item.updated' && active) {
      return active
    }
    stack.push(fallback)
    this.pending.set(type, stack)
    return fallback
  }

  start(id: string, name: string, args: Data, index: number, base: () => Base) {
    const group = this.calls.get(id) ?? []
    const existing = group[index]
    if (existing) {
      if (existing.kind === 'command' && !existing.input && (args.command || args.cmd)) {
        Object.assign(existing, describe(name, args))
      }
      return
    }
    const row: Action = {
      ...base(),
      type: 'action',
      ...describe(name, args),
      state: 'running',
      output: ''
    }
    group.push(row)
    this.calls.set(id, group)
    return row
  }

  result(id: string, data: Data, at: number, complete = true) {
    const output = clean(
      content(
        data.aggregated_output ??
          data.output ??
          data.content ??
          object(data.result).content ??
          data.result
      ) ||
        content(data.error) ||
        text(data.stdout) ||
        text(data.stderr)
    )
    for (const row of this.calls.get(id) ?? []) {
      if (output) {
        row.output = output
      }
      if (complete) {
        row.state = failed(data) ? 'failed' : 'done'
        row.end = at
        const ms = Number(data.duration_ms)
        if (ms > 0 && Number.isFinite(ms)) {
          row.at = at - ms
        }
      }
    }
  }

  close(end: number, interrupted: boolean) {
    for (const group of this.calls.values()) {
      for (const action of group) {
        if (action.state !== 'running') {
          continue
        }
        action.state = interrupted ? 'failed' : 'done'
        action.end = end
      }
    }
    this.calls.clear()
    this.pending.clear()
  }
}
