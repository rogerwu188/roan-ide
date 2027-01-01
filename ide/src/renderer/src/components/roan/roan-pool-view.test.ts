import { beforeAll, describe, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanTaskDetail, RoanWorker } from '../../../../shared/roan/types'
import { executorState, poolUsage, poolView, summarizePool, taskInsight } from './roan-pool-view'

beforeAll(() => setRendererUiLanguage('zh'))

// 模拟数据：字段名与服务端 worker_view / worker_capacity / task_view / op_status 一致，数值为虚构。
function cap(adapter: string, total: number, free: number, extra: Record<string, unknown> = {}) {
  return {
    adapter,
    name: adapter,
    total,
    running: total - free,
    free,
    available: free,
    reason: null,
    status_label: free ? '可用' : '暂忙',
    ...extra
  }
}

function worker(id: string, host: string, extra: Partial<RoanWorker> = {}): RoanWorker {
  return {
    id,
    host,
    status: 'online',
    adapters: ['claude_code', 'codex'],
    usage: [
      { adapter: 'claude_code', health: 'ok', health_label: '可用', usable: true, blocked: false },
      { adapter: 'codex', health: 'ok', health_label: '可用', usable: true, blocked: false }
    ],
    executor_capacity: [cap('claude_code', 3, 2), cap('codex', 2, 2)],
    ...extra
  }
}

const quotaWorker = worker('w-q', 'host-q', {
  usage: [
    {
      adapter: 'claude_code',
      health: 'ok',
      health_label: '额度用尽',
      usable: false,
      blocked: true,
      recovery_label: '预计 2026-12-22 08:00 UTC 恢复'
    },
    { adapter: 'codex', health: 'auth', health_label: '未登录', usable: false, blocked: true }
  ],
  executor_capacity: [
    cap('claude_code', 2, 2, {
      available: 0,
      reason: 'blocked',
      status_label: '额度用尽',
      recovery_label: '预计 2026-12-22 08:00 UTC 恢复'
    }),
    cap('codex', 2, 2, { available: 0, reason: 'blocked', status_label: '未登录' })
  ]
})

describe('executorState', () => {
  it('keeps quota recovery text, auth failure, unknown blocker and not-connected apart', () => {
    expect(executorState(quotaWorker, 'claude_code')).toMatchObject({
      kind: 'quota',
      recovery: '预计 2026-12-22 08:00 UTC 恢复'
    })
    expect(executorState(quotaWorker, 'codex')).toMatchObject({ kind: 'auth' })
    expect(executorState(quotaWorker, 'gemini')).toMatchObject({ kind: 'absent', label: '未接入' })
    const unknown = worker('w-u', 'host-u', {
      executor_capacity: [
        cap('claude_code', 2, 2, { available: 0, reason: 'blocked', status_label: null }),
        cap('codex', 1, 1)
      ],
      usage: [{ adapter: 'claude_code', blocked: true, usable: false }]
    })
    expect(executorState(unknown, 'claude_code')).toMatchObject({
      kind: 'unknown',
      label: '不可用（原因未知）'
    })
  })

  it('shows 恢复时间未知 when the server gives no recovery time, never a guessed one', () => {
    const w = worker('w', 'h', {
      executor_capacity: [
        cap('claude_code', 1, 1, { available: 0, reason: 'blocked', status_label: '额度用尽' })
      ],
      usage: []
    })
    expect(executorState(w, 'claude_code')).toMatchObject({
      kind: 'quota',
      recovery: '恢复时间未知'
    })
  })

  it('treats a missing executor as not connected and an offline machine as offline', () => {
    const missing = worker('w', 'h', {
      usage: [
        {
          adapter: 'codex',
          health: 'missing',
          health_label: '未安装',
          usable: false,
          blocked: true
        }
      ],
      executor_capacity: [
        cap('codex', 2, 2, { available: 0, reason: 'blocked', status_label: '未安装' })
      ]
    })
    expect(executorState(missing, 'codex').kind).toBe('absent')
    expect(executorState({ ...worker('w', 'h'), status: 'offline' }, 'claude_code').kind).toBe(
      'offline'
    )
  })

  it('falls back to slots/usage for an older server without executor_capacity', () => {
    const old: RoanWorker = {
      id: 'w-old',
      host: 'h-old',
      status: 'online',
      adapters: ['claude_code'],
      slots: [{ adapter: 'claude_code', slots: 3, running: 1 }],
      usage: [{ adapter: 'claude_code', health: 'ok', usable: true, blocked: false }]
    }
    expect(executorState(old, 'claude_code')).toMatchObject({ kind: 'ok', free: 2, total: 3 })
  })
})

describe('summarizePool', () => {
  it('counts machines by host and splits Claude / Codex / Gemini', () => {
    const workers = [
      worker('w1', 'host-a'),
      worker('w2', 'host-a'), // same machine: counted once
      quotaWorker,
      { ...worker('w3', 'host-off'), status: 'offline' },
      { ...worker('w4', 'host-gone'), status: 'revoked' }
    ]
    const s = summarizePool(workers)
    expect(s.machinesOnline).toBe(2)
    expect(s.machinesTotal).toBe(3)
    const [claude, codex, gemini] = s.adapters
    expect(claude).toMatchObject({
      adapter: 'claude_code',
      idle: 2,
      total: 5,
      machines: { ok: 1, quota: 1 }
    })
    expect(claude.recoveries).toEqual(['预计 2026-12-22 08:00 UTC 恢复'])
    expect(codex).toMatchObject({
      adapter: 'codex',
      idle: 2,
      total: 4,
      machines: { ok: 1, auth: 1 }
    })
    expect(gemini).toMatchObject({ adapter: 'gemini', idle: 0, total: 0, machines: { absent: 2 } })
    expect(s.idle).toBe(4)
    expect(s.total).toBe(9)
  })
})

it('counts in-use slots separately from unavailable slots and only marks a fully exhausted adapter', () => {
  expect(poolUsage([quotaWorker, worker('offline', 'off', { status: 'offline' })])).toEqual([
    { adapter: 'claude_code', running: 0, total: 2, exhausted: true },
    { adapter: 'codex', running: 0, total: 2, exhausted: false }
  ])
  const busy = worker('busy', 'busy', {
    executor_capacity: [cap('claude_code', 2, 0), cap('codex', 4, 0)]
  })
  expect(poolUsage([busy, { ...busy, id: 'same-host' }, quotaWorker])).toEqual([
    { adapter: 'claude_code', running: 2, total: 4, exhausted: false },
    { adapter: 'codex', running: 4, total: 6, exhausted: false }
  ])
  expect(
    poolUsage([
      { id: 'old', status: 'online', slots: [{ adapter: 'codex', slots: 3, running: 1 }] }
    ])
  ).toEqual([
    { adapter: 'claude_code', running: 0, total: 0, exhausted: false },
    { adapter: 'codex', running: 1, total: 3, exhausted: false }
  ])
  expect(poolUsage([]).every((item) => item.total === 0 && !item.exhausted)).toBe(true)
})

describe('taskInsight', () => {
  const base = { id: ('t_' + String(1).padStart(16, '0')), kind: 'run' } as const

  function value(rows: ReturnType<typeof taskInsight>, key: string): string | undefined {
    return rows.find((r) => r.key === key)?.value
  }

  it('distinguishes a quota hold from executor capacity and shows the site message only once', () => {
    const task = { ...base, status: 'queued', waiting_reason: 'member_quota' }
    expect(value(taskInsight(task), 'queue')).toBe('等待额度')
    const details = taskInsight({
      ...task,
      queue_reason: 'member_quota',
      wait_reason: 'member_quota',
      queue_reason_text: '等待成员额度',
      wait_reason_text: '等待成员额度',
      queue_note: '等待成员额度',
      queue_position: 2
    })
    expect(value(details, 'queue')).toBe('等待成员额度')
    expect(value(details, 'position')).toContain('第 2 位')
    expect(value(details, 'position')).not.toContain('等待成员额度')
  })

  it('shows queue reason and position from the server for a queued task', () => {
    const rows = taskInsight({
      ...base,
      status: 'queued',
      queue_reason: 'adapter_quota_exhausted',
      queue_reason_text: '匹配的执行器额度已用尽',
      queue_position: 3,
      queue_note: '按优先级和提交顺序排队，实际领取顺序可能不同',
      exec_model: { state: 'pending', models: [], adapter: null, current: null, attempts: [] },
      token_usage: { state: 'pending', note: null, attempts: [] }
    } as RoanTaskDetail)
    expect(value(rows, 'queue')).toBe('匹配的执行器额度已用尽')
    expect(value(rows, 'position')).toContain('第 3 位')
    expect(value(rows, 'exec')).toContain('待分配')
    expect(value(rows, 'tokens')).toBe('结束后统计')
  })

  it('shows machine, reported model with its source, tokens and handoff/context evidence', () => {
    const rows = taskInsight({
      ...base,
      status: 'succeeded',
      worker_label: '72#机 W1',
      adapter: 'claude_code',
      continued_from: ('t_' + String(2).padStart(16, '0')),
      handoff_reason: 'quota',
      stops: [{ reason: 'QUOTA', worker_id: 'w1', published: true, commit_sha: 'a'.repeat(40) }],
      exec_model: {
        state: 'reported',
        models: ['claude-opus-5-5'],
        adapter: 'claude_code',
        current: 0,
        attempts: []
      },
      token_usage: {
        state: 'reported',
        input_tokens: 120000,
        output_tokens: 3400,
        cache_read_tokens: 90000,
        cache_write_tokens: 1000,
        cache_hit_rate: 0.75,
        total_tokens: 123400,
        note: null,
        attempts: []
      },
      receipts: [
        {
          seq: 1,
          ts: '2026-12-21T00:00:00Z',
          task_id: base.id,
          type: 'handoff',
          reason: 'quota',
          from_adapter: 'codex',
          to_adapter: 'claude_code',
          message: '原执行器额度用尽'
        }
      ]
    } as RoanTaskDetail)
    expect(value(rows, 'exec')).toBe('72#机 W1 · Claude · claude-opus-5-5')
    expect(value(rows, 'source')).toBe('执行器上报')
    expect(value(rows, 'tokens')).toBe(
      '输入 12万 · 输出 3,400 · 缓存读 9万 · 缓存写 1,000 · 命中 75%'
    )
    expect(value(rows, 'handoff')).toBe('原执行器额度用尽（Codex → Claude）')
    expect(value(rows, 'restore')).toBe('接续自 ' + ('t_' + String(2).padStart(16, '0')) + ' · 检查点 aaaaaaa（已推送）')
    expect(rows.some((r) => r.key === 'queue')).toBe(false)
  })

  it('distinguishes no server price, missing price and a real zero', () => {
    const done = { ...base, status: 'succeeded' }
    expect(
      value(taskInsight({ ...done, token_usage: { state: 'reported' } } as RoanTaskDetail), 'usd')
    ).toBe('服务端未报价')
    expect(
      value(
        taskInsight({
          ...done,
          token_usage: { state: 'reported', usd: { total: null, missing: 2 } }
        } as RoanTaskDetail),
        'usd'
      )
    ).toBe('缺报（2 条未计价）')
    expect(
      value(
        taskInsight({
          ...done,
          token_usage: { state: 'reported', usd: { total: 0, missing: 0 } }
        } as RoanTaskDetail),
        'usd'
      )
    ).toBe('USD 0.00')
    expect(
      value(taskInsight({ ...done, usd: { total: 1.25, missing: 0 } } as RoanTaskDetail), 'usd')
    ).toBe('USD 1.25')
  })

  it('does not invent handoff or context rows without evidence', () => {
    const rows = taskInsight({
      ...base,
      status: 'running',
      worker_label: '71#机 W2',
      adapter: 'codex',
      exec_model: { state: 'unreported', models: [], adapter: 'codex', current: 0, attempts: [] }
    } as RoanTaskDetail)
    expect(rows.map((r) => r.key)).toEqual(['exec', 'source', 'tokens', 'usd'])
    expect(value(rows, 'source')).toBe('执行中')
    expect(value(rows, 'tokens')).toBe('未返回')
  })
})

it('keeps site capacity and subscriptions separate even for duplicate workers with blocked local logins', () => {
  const view = poolView([quotaWorker, { ...quotaWorker, id: 'same-host' }, worker('w', 'h')], {
    slots: { total: 26, running: 1 },
    terminals: [
      {
        host: 'host-q',
        name: 'Cloud',
        number: 42,
        type: 'cloud',
        access: {
          claude: { state: 'api', label: 'API', label_en: 'API' },
          gpt: { state: 'api', label: 'API', label_en: 'API' }
        }
      }
    ]
  })
  expect(view.counts).toEqual({ total: 26, idle: 25 })
  expect(view.terminals).toHaveLength(2)
  expect(view.terminals[0].access.map((a) => a.state)).toEqual(['api', 'api', 'signed_out'])
  expect(view.subscriptions.map((a) => [a.signedIn, a.idle])).toEqual([
    [1, 2],
    [1, 2],
    [0, 0]
  ])
  expect(poolView([quotaWorker]).terminals[0].access[1].state).toBe('signed_out')
})
