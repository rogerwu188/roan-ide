import { expect, it } from 'vitest'
import { buildSettingsNavigationMetadata } from './build-settings-navigation-metadata'

function sectionIds(options: { isWebClient: boolean; botsEnabled: boolean }): string[] {
  return buildSettingsNavigationMetadata({
    isMac: true,
    isWindows: false,
    repos: [],
    ...options
  }).map((section) => section.id)
}

it('shows Bots and Shared Links on the desktop, and keeps Bots reachable while bots are off', () => {
  const on = sectionIds({ isWebClient: false, botsEnabled: true })
  expect(on).toContain('bots')
  expect(on).toContain('shared-links')

  const off = sectionIds({ isWebClient: false, botsEnabled: false })
  expect(off).toContain('bots')
  expect(off).not.toContain('shared-links')

  const web = sectionIds({ isWebClient: true, botsEnabled: true })
  expect(web).not.toContain('bots')
  expect(web).not.toContain('shared-links')
})
