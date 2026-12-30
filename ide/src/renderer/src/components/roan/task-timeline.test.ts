import { expect, it } from 'vitest'
import { taskTimeline } from './task-timeline'
import { TaskEventBuffer } from './use-task-events'

const stdout = (payload: unknown, i: number) => ({
  id: i + 1,
  kind: 'stdout',
  ts: new Date(1700000000000 + i * 1000).toISOString(),
  payload
})

it('Claude Code pairs parallel tools by tool_use_id and does not render private thinking', () => {
  const steps = taskTimeline(
    [
      {
        type: 'assistant',
        message: {
          id: 'm1',
          role: 'assistant',
          content: [
            { type: 'thinking', thinking: 'private notes' },
            { type: 'text', text: 'Inspecting the map.' },
            {
              type: 'tool_use',
              id: 'a',
              name: 'Bash',
              input: { description: 'List trails', command: 'ls trails' }
            },
            {
              type: 'tool_use',
              id: 'b',
              name: 'Edit',
              input: { file_path: '/demo/map.ts', new_string: 'x' }
            }
          ]
        }
      },
      {
        type: 'user',
        message: {
          role: 'user',
          content: [
            {
              type: 'tool_result',
              tool_use_id: 'b',
              content: [{ type: 'text', text: 'read only' }],
              is_error: true
            }
          ]
        }
      },
      {
        type: 'user',
        message: {
          role: 'user',
          content: [{ type: 'tool_result', tool_use_id: 'a', content: 'north\nsouth' }]
        }
      }
    ].map(stdout)
  )
  expect(steps).toMatchObject([
    { type: 'phase', stage: 'thinking', end: 1700000000000 },
    { type: 'message', text: 'Inspecting the map.' },
    {
      type: 'action',
      title: 'List trails',
      input: 'ls trails',
      output: 'north\nsouth',
      state: 'done',
      end: 1700000002000
    },
    {
      type: 'action',
      title: 'map.ts',
      kind: 'edit',
      output: 'read only',
      state: 'failed',
      end: 1700000001000
    }
  ])
  expect(JSON.stringify(steps)).not.toContain('private notes')
})

it('Codex merges item updates and a full live preview, preserving only the final message', () => {
  const command = { type: 'command_execution', id: 'item_2', command: 'check map.ts' }
  const preview = (text: string) => ({ kind: 'live', payload: { message_id: 'item_1', text } })
  const steps = taskTimeline([
    preview('I'),
    preview('I will'),
    ...[
      {
        type: 'item.completed',
        item: { id: 'item_1', type: 'agent_message', text: 'I will check.' }
      },
      { type: 'item.started', item: { ...command, status: 'in_progress' } },
      { type: 'item.updated', item: { ...command, aggregated_output: 'partial' } },
      { type: 'item.completed', item: { ...command, aggregated_output: 'bad map', exit_code: 1 } },
      {
        type: 'item.completed',
        item: {
          id: 'item_3',
          type: 'file_change',
          changes: [
            { kind: 'update', path: 'src/map.ts' },
            { kind: 'add', path: 'src/key.ts' }
          ]
        }
      },
      {
        type: 'item.completed',
        item: {
          id: 'item_4',
          type: 'mcp_tool_call',
          server: 'maps',
          tool: 'find',
          result: { content: [{ type: 'text', text: 'river' }] }
        }
      }
    ].map(stdout)
  ])
  expect(steps).toMatchObject([
    { type: 'message', text: 'I will check.', live: false },
    {
      kind: 'command',
      title: 'check map.ts',
      output: 'bad map',
      state: 'failed',
      at: 1700000001000,
      end: 1700000003000
    },
    { kind: 'edit', title: 'map.ts' },
    { kind: 'create', title: 'key.ts' },
    { kind: 'tool', title: 'maps · find', output: 'river' }
  ])
})

it('pairs unmatched Codex command completions newest first without consuming named calls', () => {
  const command = { type: 'command_execution' }
  const start = { type: 'item.started', item: command }
  const done = { type: 'item.completed', item: { ...command, exit_code: 0 } }
  const steps = taskTimeline(
    [
      start,
      start,
      { type: 'item.started', item: { ...command, id: 'named' } },
      { type: 'item.completed', item: { ...command, exit_code: 1 } },
      { type: 'item.completed', item: { ...command, id: 'named', command: 'check\necho ok' } },
      done,
      done
    ].map(stdout)
  )
  expect(steps).toMatchObject([
    { state: 'done', title: '', input: '', at: 1700000000000, end: 1700000005000 },
    { state: 'failed', at: 1700000001000, end: 1700000003000 },
    { state: 'done', title: 'check', at: 1700000002000, end: 1700000004000 },
    { state: 'done', at: 1700000006000 }
  ])
})

it('Gemini joins deltas, bounds output and updates todo status in place', () => {
  const plan = (status: string) => ({
    type: 'tool_use',
    tool_name: 'write_todos',
    tool_id: 't1',
    parameters: { todos: [{ description: 'Locate oak', status }] }
  })
  const steps = taskTimeline(
    [
      { type: 'message', role: 'user', content: 'excluded' },
      { type: 'message', role: 'assistant', content: 'Checking ', delta: true },
      { type: 'message', role: 'assistant', content: 'trees', delta: true },
      plan('in_progress'),
      {
        type: 'tool_use',
        tool_name: 'search_file_content',
        tool_id: 's2',
        parameters: { pattern: 'oak' }
      },
      { type: 'tool_result', tool_id: 's2', status: 'success', output: `${'a'.repeat(30000)}end` },
      plan('completed'),
      {
        type: 'tool_use',
        tool_name: 'run_shell_command',
        tool_id: 'c3',
        parameters: { command: 'list trees' }
      }
    ].map(stdout)
  )
  expect(steps).toMatchObject([
    { text: 'Checking trees' },
    { type: 'plan', items: [{ text: 'Locate oak', done: true, current: false }] },
    { kind: 'search', title: 'oak', state: 'done', output: expect.stringMatching(/…\na+end$/) },
    { kind: 'command', title: 'list trees', state: 'running' }
  ])
  expect(JSON.stringify(steps).length).toBeLessThan(14000)
})

it('keeps a full preview in its turn when reconnect fills gaps in a polled snapshot', () => {
  const buffer = new TaskEventBuffer()
  const preview = (text: string) => ({ kind: 'live', payload: { message_id: 'partial', text } })
  buffer.add(stdout({ type: 'item.started', item: { type: 'command_execution' } }, 1))
  buffer.add(preview('Checking the path'))
  buffer.add(preview('Check'))
  expect(taskTimeline(buffer.list()).at(-1)).toMatchObject({ text: 'Checking the path' })
  buffer.add(
    stdout(
      { type: 'item.completed', item: { type: 'agent_message', text: 'Checking the path.' } },
      5
    )
  )
  buffer.add(
    stdout({ type: 'item.completed', item: { type: 'command_execution', exit_code: 0 } }, 3)
  )
  expect(taskTimeline(buffer.list())).toMatchObject([
    { type: 'action', state: 'done' },
    { type: 'message', text: 'Checking the path.', live: false }
  ])
})

it('deduplicates fallback overlap, orders late replay and bounds a long-running task', () => {
  const buffer = new TaskEventBuffer()
  for (let id = 1; id < 5000; id++) {
    buffer.add({ id })
  }
  buffer.add({ id: 5002 })
  buffer.add({ id: '4999' })
  buffer.add({ id: 5001 })
  expect(buffer.more).toBe(true)
  expect(buffer.list().length).toBeLessThan(1500)
  expect(buffer.list().slice(-3)).toEqual([{ id: 4999 }, { id: 5001 }, { id: 5002 }])
})
