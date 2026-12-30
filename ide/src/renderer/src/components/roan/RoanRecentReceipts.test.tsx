// @vitest-environment happy-dom

import { cleanup, render, screen } from '@testing-library/react'
import { beforeAll, afterEach, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import { RoanRecentReceipts } from './RoanRecentReceipts'

beforeAll(() => setRendererUiLanguage('zh'))

afterEach(cleanup)

it('names each receipt in Chinese and never shows a raw type', () => {
  const types = [
    'accepted',
    'waiting',
    'started',
    'retry',
    'finished',
    'policy_changed',
    'something_new'
  ]
  render(
    <RoanRecentReceipts
      project=""
      events={types.map((type, seq) => ({
        seq,
        ts: '2026-12-24T10:00:00Z',
        task_id: `t_${seq}`,
        title: `任务 ${seq}`,
        type
      }))}
    />
  )
  const text = screen.getByRole('list').textContent ?? ''
  for (const label of [
    '已收到',
    '等待中',
    '已开始',
    '重新排队',
    '已结束',
    '派单策略更新',
    '更新'
  ]) {
    expect(text).toContain(label)
  }
  for (const type of types) {
    expect(text).not.toContain(type)
  }
})
