// @vitest-environment happy-dom

import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { UpdateStatus } from '../../../../../shared/updater/update-status-types'
import { shouldMountUpdateCardForStatus } from '../../../app-shell/root-surfaces/update-notification-visibility'
import { useAppStore } from '../../../store/index'
import { UpdateCard } from './UpdateCard'

const initialState = useAppStore.getState()
const initialApi = window.api

// The same gate the app uses, so a card that is never mounted cannot pass.
function Gate(): React.JSX.Element | null {
  const status = useAppStore((state) => state.updateStatus)
  return shouldMountUpdateCardForStatus(status) ? <UpdateCard /> : null
}

function show(status: UpdateStatus): void {
  act(() => useAppStore.setState({ updateStatus: status }))
}

beforeEach(() => {
  Object.assign(window, { api: { updater: { getVersion: vi.fn(async () => '0.1.15') } } })
  useAppStore.setState({ updateStatus: { state: 'idle' }, updateCardCollapsed: false })
})

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  useAppStore.setState(initialState, true)
  Object.assign(window, { api: initialApi })
})

it('answers a check the user asked for: checking, then the installed version, then goes away', async () => {
  const { container } = render(<Gate />)
  show({ state: 'checking', userInitiated: true })
  expect(screen.getByText('Checking for updates...')).toBeTruthy()
  vi.useFakeTimers()
  show({ state: 'not-available', userInitiated: true })
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0)
  })
  expect(screen.getByText("You're on the latest version. 0.1.15")).toBeTruthy()
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000)
  })
  expect(container.textContent).toBe('')
})

it('says so when the check the user asked for failed', () => {
  render(<Gate />)
  show({ state: 'not-available', userInitiated: true, checkFailed: true })
  expect(screen.getByRole('status').textContent).toBe('暂时无法检查更新，请稍后重试。')
})

it('answers again when the user checks twice in a row', async () => {
  vi.useFakeTimers()
  render(<Gate />)
  for (let round = 0; round < 2; round += 1) {
    show({ state: 'checking', userInitiated: true })
    show({ state: 'not-available', userInitiated: true })
    expect(screen.getByText(/You're on the latest version/)).toBeTruthy()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000)
    })
  }
})

it.each<UpdateStatus>([
  { state: 'checking' },
  { state: 'not-available' },
  { state: 'not-available', checkFailed: true }
])('stays quiet for automatic checks: %o', (status) => {
  const { container } = render(<Gate />)
  show(status)
  expect(container.textContent).toBe('')
})
