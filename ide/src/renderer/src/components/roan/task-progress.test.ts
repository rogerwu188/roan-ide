import { beforeAll, expect, it } from 'vitest'
import { setRendererUiLanguage, translate } from '@/i18n/i18n'
import { taskHistory } from './task-history'
import { activity, eventAction, latestFinishing, uploadPercent } from './task-progress'

beforeAll(() => setRendererUiLanguage('en'))

const first = '2026-12-24T01:00:00Z'
const second = '2026-12-24T01:15:00Z'
const third = '2026-12-24T02:00:00Z'

it('uses the latest upload across independent polls without reviving a finished or retried run', () => {
  const task = { id: 't', status: 'running', attempt: 1 }
  const push = { stage: 'push', at: first } as const
  const upload = { stage: 'upload', pct: 43, at: second } as const
  const row = { ...task, finishing: upload }
  expect(latestFinishing({ ...task, finishing: push }, row)).toBe(upload)
  expect(latestFinishing(row, { ...task, finishing: push })).toBe(upload)
  expect(latestFinishing({ ...task, attempt: 2 }, row)).toBeUndefined()
  expect(latestFinishing({ ...task, status: 'succeeded', finishing: null }, row)).toBeNull()
})

it('joins stops and retries to the next lease without double counting a return to the original terminal', () => {
  const runs = [
    { worker_id: 'a', worker_label: '73#机 W1', adapter: 'claude_code', started_at: first },
    { worker_id: 'b', worker_label: '72#机 W1', adapter: 'codex', started_at: second },
    { worker_id: 'a', worker_label: '73#机 W1', adapter: 'codex', started_at: third }
  ]
  const task = {
    id: 'test',
    status: 'running',
    started_at: third,
    leased_at: third,
    run_attempts: runs.map((r) => ({ worker_id: r.worker_id, leased_at: r.started_at })),
    stops: [
      { reason: 'QUOTA', worker_id: 'a', at: '2026-12-24T01:14:00Z' },
      { reason: 'LEASE_EXPIRED', worker_id: 'b', at: '2026-12-24T01:59:00Z' }
    ],
    receipts: [
      ...runs.map((r) => ({ ...r, type: 'started', ts: r.started_at })),
      {
        type: 'retry',
        ts: '2026-12-24T01:14:01Z',
        from_worker: 'a',
        to_worker: 'b',
        reason: 'QUOTA'
      },
      { type: 'addition_received', ts: '2026-12-24T01:25:00Z', addition_id: 'note' }
    ].map((r, seq) => ({ ...r, seq, task_id: 'test' }))
  }
  expect(taskHistory(task, translate)).toEqual([
    { at: Date.parse(first), text: 'Started on 73#' },
    { at: Date.parse(second), text: '73# ran out of Claude quota. Continued on 72#' },
    { at: Date.parse('2026-12-24T01:25:00Z'), text: 'Follow-up received' },
    { at: Date.parse(third), text: '72# lost connection. Restarted on 73#' }
  ])
  expect(
    activity(
      task,
      [
        { kind: 'command', ts: second },
        { kind: 'mem', ts: '2026-12-24T02:10:00Z' }
      ],
      translate
    )
  ).toMatchObject({
    start: Date.parse(first),
    at: Date.parse(third),
    action: 'Working on the task'
  })
})

it('recognizes structured executor events without exposing the payload', () => {
  const action = (payload: unknown) => eventAction({ kind: 'stdout', payload }, translate)
  expect(
    action({
      type: 'item.completed',
      item: {
        type: 'command_execution',
        aggregated_output: 'Test Files  3 passed (3)\nTests  12 passed (12)'
      }
    })
  ).toBe('Tests · 12 passed / 0 failed')
  expect(action({ type: 'item.started', item: { type: 'command_execution' } })).toBe(
    'Running a command'
  )
  expect(
    action({ type: 'assistant', message: { content: [{ type: 'tool_use', name: 'WebSearch' }] } })
  ).toBe('Searching the web')
  expect(action({ type: 'tool_use', name: 'Read' })).toBe('Using a tool')
  expect(
    action({
      type: 'item.completed',
      item: { type: 'command_execution', command: 'git commit -m hello', exit_code: 0 }
    })
  ).toBe('Created a commit')
  expect(action({ type: 'unknown', text: 'task_id=private' })).toBe('')
})

it('uses agent output time ahead of generic output and new events for both list and conversation', () => {
  const task = {
    id: 't',
    status: 'running',
    leased_at: first,
    last_agent_output_at: second,
    last_output_at: third
  }
  expect(activity(task, [], translate).at).toBe(Date.parse(second))
  const events = [{ kind: 'attachment', ts: third }]
  expect(activity(task, events, translate).at).toBe(Date.parse(second))
  expect(activity({ ...task, last_agent_output_at: null }, events, translate).at).toBe(
    Date.parse(third)
  )
})

it('shows a stall warning only on explicit suspicion regardless of quiet time, state or reason', () => {
  const task = { id: 't', status: 'running' }
  const stall = {
    suspected: false,
    state: 'no_evidence',
    reasons: [],
    reason_text: '没有可用证据',
    quiet_s: 1200,
    quiet_threshold_s: 300,
    achievement_at: null
  }
  expect(activity({ ...task, stall }, [], translate).stall).toBe('')
  expect(activity({ ...task, stall: { ...stall, state: 'suspected' } }, [], translate).stall).toBe(
    ''
  )
  expect(
    activity(
      {
        ...task,
        stall: { ...stall, state: 'suspected', suspected: true, reason_text: '长时间没有进展' }
      },
      [],
      translate
    ).stall
  ).toBe('The task may be stuck')
})

it('keeps a listed upload below 100% until the run moves on', () => {
  expect(uploadPercent({ stage: 'upload', pct: 43 })).toBe('43%')
  expect(uploadPercent({ stage: 'upload', pct: 99.6 })).toBe('99%')
  expect(uploadPercent({ stage: 'upload', done: 50, size: 50 })).toBe('99%')
})
