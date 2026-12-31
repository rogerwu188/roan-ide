// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { useAppStore } from '@/store'
import { getDefaultSettings } from '../../../../../shared/roan-profiles/constants'
import { SidebarHeaderActions } from './sidebar-header-actions'

afterEach(() => {
  cleanup()
  useAppStore.setState(useAppStore.getInitialState(), true)
})

it('opens the three-item Add project menu from the folder plus button', async () => {
  useAppStore.setState({ settings: getDefaultSettings('/home/test') })
  const { container } = render(
    <TooltipProvider>
      <SidebarHeaderActions onWorkspaceBoardMenuOpenChange={() => {}} />
    </TooltipProvider>
  )
  const folderPlus = container.querySelectorAll('.lucide-folder-plus')
  expect(folderPlus).toHaveLength(1)
  expect(container.querySelector('.lucide-chevron-down')).toBeNull()

  const trigger = screen.getByRole('button', { name: 'Add project' })
  expect(trigger.contains(folderPlus[0])).toBe(true)
  fireEvent.pointerDown(trigger, { button: 0, pointerType: 'mouse' })

  const items = await screen.findAllByRole('menuitem', { name: /…/ })
  expect(items.map((item) => item.textContent?.match(/^[^…]+…/)?.[0])).toEqual([
    'Browse folder…',
    'Clone from URL…',
    'Create new project…'
  ])
  expect(screen.getByRole('menu').textContent).toContain('Add project')
  expect(screen.queryByRole('dialog')).toBeNull()
})
