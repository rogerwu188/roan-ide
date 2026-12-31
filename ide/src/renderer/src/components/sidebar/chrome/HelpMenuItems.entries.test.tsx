// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { DropdownMenu, DropdownMenuContent } from '@/components/ui/dropdown-menu'
import { TooltipProvider } from '@/components/ui/tooltip'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import type { RoanAuthStatus } from '../../../../../shared/roan/types'
import { HelpMenuItems } from './HelpMenuItems'

const { openHelpLink } = vi.hoisted(() => ({ openHelpLink: vi.fn() }))
vi.mock('./help-link-open', () => ({ openHelpLink }))

afterEach(cleanup)

it('lists the restored Help rows and opens the signed-in site docs', () => {
  const onOpenFeedback = vi.fn()
  render(
    <TooltipProvider>
      <DropdownMenu open>
        <DropdownMenuContent>
          <HelpMenuItems
            milestones={{ done: 2, total: 5 }}
            dividers="default"
            isRestartingRoan={false}
            onRestartRoan={() => {}}
            onOpenFeedback={onOpenFeedback}
            lastShowOnboardingAtRef={{ current: 0 }}
          />
        </DropdownMenuContent>
      </DropdownMenu>
    </TooltipProvider>
  )
  const rows = screen.getAllByRole('menuitem')
  expect(rows).toHaveLength(9)
  const [, feedback, , , docs, changelog, github] = rows

  fireEvent.click(feedback)
  expect(onOpenFeedback).toHaveBeenCalledTimes(1)

  // Signing in to another site after the menu rendered must still change where Docs goes.
  act(() => applyRoanAuthStatus({ baseUrl: 'https://second.example' } as RoanAuthStatus))
  for (const row of [docs, changelog, github]) {
    fireEvent.click(row)
  }
  expect(openHelpLink.mock.calls.map(([url]) => url)).toEqual([
    'https://second.example/admin#docs',
    'https://github.com/rogerwu188/roan-ide/releases',
    'https://github.com/rogerwu188/roan-ide'
  ])
})
