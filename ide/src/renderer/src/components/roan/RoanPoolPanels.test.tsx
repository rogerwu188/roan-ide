// @vitest-environment happy-dom
import { cleanup, render, screen } from '@testing-library/react'
import { beforeAll, afterEach, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanApi, RoanTaskDetail } from '../../../../shared/roan/types'
import { RoanTaskDetails } from './RoanTaskDetails'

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

it('task details show the summary before receipts, only from server fields', () => {
  mockApi({ openExternal: async () => undefined })
  const detail = {
    id: ('t_' + String(1).padStart(16, '0')),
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
      { seq: 5, ts: '2026-12-21T00:00:00Z', task_id: ('t_' + String(1).padStart(16, '0')), type: 'waiting' }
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
