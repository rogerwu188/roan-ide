// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import AutomationsPage from './AutomationsPage'

const navigation = vi.hoisted(() => ({
  pendingAutomationRunNavigation: false,
  listeners: new Set<() => void>()
}))
vi.mock('@/store/use-app-store-keys', async () => {
  const { useSyncExternalStore } = await import('react')
  return {
    useAppStoreFields: (_: unknown, select: (v: typeof navigation) => boolean) =>
      useSyncExternalStore(
        (listener) => {
          navigation.listeners.add(listener)
          return () => {
            navigation.listeners.delete(listener)
          }
        },
        () => select(navigation)
      )
  }
})
vi.mock('./use-automations-page-controller', () => ({ useAutomationsPageController: () => ({}) }))
vi.mock('./AutomationsPageSurface', () => ({
  AutomationsPageSurface: () => <input aria-label="draft" />
}))
vi.mock('./pool/PoolAutomationsPage', () => ({
  PoolAutomationsPage: () => <input aria-label="project" />
}))

const member = {
  baseUrl: 'https://team.invalid',
  configured: true,
  source: 'keychain' as const,
  keyPrefix: null,
  me: { name: 'Sam', role: 'member', live_v1: true }
}

beforeEach(() => {
  vi.stubGlobal('api', { roan: {} })
  navigation.pendingAutomationRunNavigation = false
  applyRoanAuthStatus(null)
  roanUi.resetAccount()
})
afterEach(() => {
  cleanup()
  expect(getRoanUiState().panelOpen).toBe(false)
  expect(getRoanUiState().poolEntry).toBeNull()
  roanUi.closeLogin()
  vi.unstubAllGlobals()
})

it('preserves the original automation editor and its draft across a member login', async () => {
  render(<AutomationsPage />)
  expect(screen.getByLabelText('project')).toBeTruthy()
  fireEvent.click(screen.getAllByRole('button')[1])
  const draft = screen.getByLabelText('draft')
  fireEvent.input(draft, { target: { value: 'Check sample project' } })
  const pending = roanUi.requestLogin()
  act(() => applyRoanAuthStatus(member))
  roanUi.closeLogin(true)
  expect(await pending).toBe(true)
  expect(screen.getByLabelText('draft')).toBe(draft)
  fireEvent.click(screen.getAllByRole('button')[0])
  expect(screen.getByLabelText('project')).toBeTruthy()
})

it('opens an incoming run on the original surface even while viewing pool automations', () => {
  applyRoanAuthStatus(member)
  roanUi.resetAccount()
  render(<AutomationsPage />)
  expect(screen.getByLabelText('project')).toBeTruthy()
  act(() => {
    navigation.pendingAutomationRunNavigation = true
    navigation.listeners.forEach((notify) => notify())
  })
  expect(screen.getByLabelText('draft')).toBeTruthy()
})
