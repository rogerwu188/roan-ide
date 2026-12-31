// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { DropdownMenu, DropdownMenuContent } from '@/components/ui/dropdown-menu'
import type { UpdateStatus } from '../../../../../shared/updater/update-status-types'
import { useAppStore } from '../../../store/index'
import { HelpMenuItems } from './HelpMenuItems'

const initialState = useAppStore.getState()
const initialApi = window.api
const check = vi.fn(async () => {})

beforeEach(() => {
  check.mockClear()
  Object.assign(window, { api: { updater: { check } } })
})

afterEach(() => {
  cleanup()
  useAppStore.setState(initialState, true)
  Object.assign(window, { api: initialApi })
})

function open(updateStatus: UpdateStatus): HTMLElement {
  useAppStore.setState({ updateStatus, updateCardCollapsed: true })
  render(
    <DropdownMenu open>
      <DropdownMenuContent>
        <HelpMenuItems
          milestones={null}
          dividers="default"
          isRestartingRoan={false}
          onRestartRoan={() => {}}
          onOpenFeedback={() => {}}
          lastShowOnboardingAtRef={{ current: 0 }}
        />
      </DropdownMenuContent>
    </DropdownMenu>
  )
  return screen.getByTestId('help-check-for-updates')
}

it.each<UpdateStatus>([
  { state: 'idle' },
  { state: 'not-available' },
  { state: 'downloaded', version: '0.1.16' }
])('checks and opens a collapsed card: %o', (status) => {
  fireEvent.click(open(status))
  expect(check).toHaveBeenCalledTimes(1)
  expect(useAppStore.getState().updateCardCollapsed).toBe(false)
})

it('shows the progress during a download and opens the card instead of checking again', () => {
  const item = open({ state: 'downloading', percent: 42.6, version: '0.1.16' })
  expect(item.textContent).toMatch(/43%/)
  fireEvent.click(item)
  expect(check).not.toHaveBeenCalled()
  expect(useAppStore.getState().updateCardCollapsed).toBe(false)
})
