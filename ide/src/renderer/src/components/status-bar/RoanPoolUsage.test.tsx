// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeAll, expect, it } from 'vitest'
import type { ComponentProps } from 'react'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanApi } from '../../../../shared/roan/types'
import { applyRoanAuthStatus } from '../roan/roan-auth-state'
import { getRoanUiState, roanUi } from '../roan/roan-ui-state'
import { StatusBarUsageArea } from './StatusBarUsageArea'

beforeAll(() => setRendererUiLanguage('zh'))

const originalApi = Object.getOwnPropertyDescriptor(window, 'api')
const auth = {
  configured: true,
  source: 'env' as const,
  keyPrefix: null,
  baseUrl: 'https://test.invalid',
  reviewOwner: 'owner',
  me: { name: '测试' }
}
const controller = { isEmptyUsageState: true, rosterProviders: [] } as unknown as ComponentProps<
  typeof StatusBarUsageArea
>['controller']

afterEach(() => {
  cleanup()
  applyRoanAuthStatus(null)
  roanUi.resetAccount()
  if (originalApi) {
    Object.defineProperty(window, 'api', originalApi)
  } else {
    Reflect.deleteProperty(window, 'api')
  }
})

it('switches from local usage to online seats, then forgets them across account changes and logout', async () => {
  const pending = Promise.withResolvers<Awaited<ReturnType<RoanApi['listWorkers']>>>()
  const roan: Pick<RoanApi, 'listWorkers'> = { listWorkers: () => pending.promise }
  Object.defineProperty(window, 'api', { configurable: true, value: { roan } })
  const { container } = render(<StatusBarUsageArea controller={controller} />)
  expect(container.querySelector('[data-usage-area]')).toBeTruthy()
  act(() => applyRoanAuthStatus(auth))
  expect(container.querySelector('[data-usage-area]')).toBeNull()
  expect(screen.getByText('正在读取算力池')).toBeTruthy()
  pending.resolve({
    ok: true,
    workers: [
      {
        id: 'a',
        status: 'online',
        adapters: ['claude_code', 'codex'],
        slots: [
          { adapter: 'claude_code', slots: 3, running: 1 },
          { adapter: 'codex', slots: 4, running: 0 }
        ],
        usage: [{ adapter: 'codex', health: 'quota' }]
      }
    ]
  })
  const button = await screen.findByRole('button', {
    name: /Claude Code 在用 1\/3 工位 · Codex 在用 0\/4 工位，额度用尽/
  })
  expect(button.querySelectorAll('svg')).toHaveLength(2)
  fireEvent.click(button)
  expect(getRoanUiState()).toMatchObject({ panelOpen: true, tab: 'workers' })
  roan.listWorkers = async () => ({ ok: false })
  act(() => applyRoanAuthStatus({ ...auth, reviewOwner: 'another' }))
  expect(await screen.findByText('算力池暂不可用')).toBeTruthy()
  expect(container.querySelector('[data-usage-area]')).toBeNull()
  act(() => applyRoanAuthStatus(null))
  expect(container.querySelector('[data-usage-area]')).toBeTruthy()
  expect(screen.queryByTestId('roan-pool-usage')).toBeNull()
})
