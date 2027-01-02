import { it, expect } from 'vitest'
import { recentAutomationRuns } from './OlderRunsButton'
import { linearDestination } from '../authoring/result-destination'

it('keeps older in-progress runs visible without changing the full history', () => {
  const old = { status: 'completed' } as const
  const active = { status: 'dispatched' } as const
  const history = [...Array.from({ length: 11 }, () => old), active]
  expect(recentAutomationRuns(history)).toEqual([...history.slice(0, 10), active])
  expect(history).toHaveLength(12)
})
it('preserves saved references and full issue links', () => {
  const saved = { linearIssue: 'Operations-12', label: 'Publication', ref: 'linear:alpha:a' }
  expect(linearDestination('Publication', saved)).toBe(saved)
  const url = 'https://linear.app/alpha/issue/Operations-14'
  expect(linearDestination(url, saved)).toEqual({ linearIssue: url })
  expect(linearDestination(' Operations-33 ', saved)).toEqual({ linearIssue: 'Operations-33' })
  expect(linearDestination('https://example.com/Operations-33', saved)).toBeNull()
})
