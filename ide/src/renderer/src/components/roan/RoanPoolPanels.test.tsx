// @vitest-environment happy-dom
import { cleanup, render, screen, within } from '@testing-library/react'
import { beforeAll, afterEach, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanApi, RoanTaskDetail, RoanWorker } from '../../../../shared/roan/types'
import { RoanTaskDetails } from './RoanTaskDetails'
import { RoanWorkersPanel } from './RoanWorkersPanel'

beforeAll(() => setRendererUiLanguage('zh'))

// 只用模拟数据，不连接调度中心、不读凭据。
const originalApi = Object.getOwnPropertyDescriptor(window, 'api')

afterEach(() => {
  cleanup()
  if (originalApi) {
    Object.defineProperty(window, 'api', originalApi)
  } else {
    delete (window as { api?: unknown }).api
  }
})

function mockApi(roan: Partial<RoanApi>): void {
  Object.defineProperty(window, 'api', { configurable: true, value: { roan } })
}

const workers: RoanWorker[] = [
  {
    id: 'w1',
    host: 'host-a',
    status: 'online',
    worker_label: '71#机 W1',
    adapters: ['claude_code', 'codex'],
    slots: [
      { adapter: 'claude_code', slots: 2, running: 0 },
      { adapter: 'codex', slots: 2, running: 0 }
    ],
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
      {
        adapter: 'claude_code',
        total: 2,
        running: 0,
        free: 2,
        available: 0,
        reason: 'blocked',
        status_label: '额度用尽',
        recovery_label: '预计 2026-12-22 08:00 UTC 恢复'
      },
      {
        adapter: 'codex',
        total: 2,
        running: 0,
        free: 2,
        available: 0,
        reason: 'blocked',
        status_label: '未登录'
      }
    ]
  },
  {
    id: 'w2',
    host: 'host-b',
    status: 'online',
    worker_label: '72#机 W1',
    adapters: ['claude_code'],
    slots: [{ adapter: 'claude_code', slots: 3, running: 1 }],
    usage: [
      { adapter: 'claude_code', health: 'ok', health_label: '可用', usable: true, blocked: false }
    ],
    executor_capacity: [
      {
        adapter: 'claude_code',
        total: 3,
        running: 1,
        free: 2,
        available: 2,
        reason: null,
        status_label: '可用'
      }
    ],
    running_tasks: [{ id: ('t_' + String(1).padStart(16, '0')), title: '已有任务' }]
  },
  { id: 'w3', host: 'host-c', status: 'offline', worker_label: '73#机 W1', adapters: ['codex'] }
]

it('workers panel keeps its entry and shows machine / slot totals split by executor', async () => {
  mockApi({ listWorkers: async () => ({ ok: true, workers, server: { disk_free_mb: 2048 } }) })
  render(<RoanWorkersPanel />)
  const summary = await screen.findByTestId('roan-pool-summary')
  expect(screen.getByText('算力池（只读）')).toBeTruthy()
  expect(summary.textContent).toContain('机器 在线 2 / 共 3')
  expect(summary.textContent).toContain('工位 空闲 2 / 共 7')
  const claude = within(screen.getByTestId('roan-pool-adapter-claude_code'))
  expect(claude.getByText('额度耗尽 1 台')).toBeTruthy()
  expect(claude.getByText('预计 2026-12-22 08:00 UTC 恢复')).toBeTruthy()
  expect(
    within(screen.getByTestId('roan-pool-adapter-codex')).getByText('认证失败 1 台')
  ).toBeTruthy()
  expect(screen.getByTestId('roan-pool-adapter-gemini').textContent).toContain('未接入')
  // every machine card keeps the same three executor rows
  const badges = screen.getAllByTestId('roan-executor-badges')
  expect(badges).toHaveLength(3)
  for (const b of badges) {
    expect(b.children).toHaveLength(3)
  }
  expect(screen.getByText('已有任务')).toBeTruthy()
})

it('task details show the summary before receipts, only from server fields', () => {
  mockApi({ openExternal: async () => undefined })
  const detail = {
    id: ('t_' + String(2).padStart(16, '0')),
    kind: 'run',
    status: 'queued',
    project: 'demo',
    queue_reason: 'slots_full',
    queue_reason_text: '可用工位已满',
    queue_position: 2,
    queue_note: '按优先级和提交顺序排队，实际领取顺序可能不同',
    exec_model: { state: 'pending', models: [], adapter: null, current: null, attempts: [] },
    token_usage: { state: 'pending', note: null, attempts: [] },
    receipts: [
      { seq: 5, ts: '2026-12-21T00:00:00Z', task_id: ('t_' + String(2).padStart(16, '0')), type: 'waiting' }
    ]
  } as RoanTaskDetail
  const { container } = render(<RoanTaskDetails detail={detail} branch={null} />)
  const insight = screen.getByTestId('roan-task-insight')
  expect(screen.getByTestId('roan-insight-queue').textContent).toBe('可用工位已满')
  expect(screen.getByTestId('roan-insight-position').textContent).toContain('第 2 位')
  expect(screen.getByTestId('roan-insight-usd').textContent).toBe('服务端未报价')
  const receiptsTitle = screen.getByText('回执')
  // insight is rendered before the receipts section
  expect(
    insight.compareDocumentPosition(receiptsTitle) & Node.DOCUMENT_POSITION_FOLLOWING
  ).toBeTruthy()
  expect(container.textContent).toContain('等待中')
})
