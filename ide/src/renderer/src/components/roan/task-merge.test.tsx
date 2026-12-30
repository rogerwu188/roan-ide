// @vitest-environment happy-dom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeAll, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanTask } from '../../../../shared/roan/types'
import { RoanRunStatus } from './RoanRunStatus'

beforeAll(() => setRendererUiLanguage('zh'))
afterEach(async () => {
  cleanup()
  await setRendererUiLanguage('zh')
})

function shown(merge: RoanTask['merge']): string | null | undefined {
  cleanup()
  render(<RoanRunStatus task={{ id: 't', status: 'succeeded', merge }} />)
  return screen.queryByTestId('roan-merge-status')?.textContent
}

const merging = { state_text: '合并中', state_text_en: 'Merging' }
const releasing = {
  state_text: '发布中',
  state_text_en: 'Releasing',
  release_state: 'checking'
} as const
const released = {
  state_text: '已发布 0.5.123',
  state_text_en: 'Released 0.5.123',
  release_state: 'published',
  version: '0.5.123',
  settled: true
} as const

it('shows on the task card where the merge and release stand', () => {
  expect(shown(undefined)).toBeUndefined()
  expect(shown(null)).toBeUndefined()
  expect(shown(merging)).toBe('合并和发布 · 合并中')
  expect(shown(releasing)).toBe('合并和发布 · 发布中')
  expect(shown(released)).toBe('合并和发布 · 已发布 0.5.123')
  expect(
    shown({
      state_text: '已合并，发布未确认：线上版本没有变化',
      state_text_en: 'Merged, release not confirmed: the online version has not changed',
      release_state: 'unconfirmed',
      version: null
    })
  ).toBe('合并和发布 · 已合并，发布未确认：线上版本没有变化')
})

it.each([
  ['en', 'Merge and release · Releasing', 'Merge and release · Released 0.5.123'],
  ['ko', '병합 및 릴리스 · 릴리스 중', '병합 및 릴리스 · 0.5.123 릴리스됨'],
  ['es', 'Fusión y publicación · Publicando', 'Fusión y publicación · Versión 0.5.123 publicada']
] as const)('is translated (%s)', async (locale, live, done) => {
  await setRendererUiLanguage(locale)
  expect(shown(releasing)).toBe(live)
  expect(shown(released)).toBe(done)
})
