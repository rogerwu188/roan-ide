import { describe, expect, it } from 'vitest'
import { COMMUNITY_MARKETPLACE_GIT_SOURCE } from './plugin-install-link'
import { COMMUNITY_MIRROR_URL } from './plugin-mirror.test-fixture'
import { pluginInstallTrustee } from './plugin-repository-link'

describe('pluginInstallTrustee', () => {
  it('names the publisher of a community plugin mirrored in ROAN IDE’s organization (#50922)', () => {
    expect(
      pluginInstallTrustee({
        url: COMMUNITY_MIRROR_URL,
        publisher: 'harsh97',
        catalogUrl: COMMUNITY_MARKETPLACE_GIT_SOURCE.url
      })
    ).toBe('harsh97')
  })

  it('names the repository owner for an ROAN IDE repository listed by any other catalog', () => {
    expect(
      pluginInstallTrustee({
        url: COMMUNITY_MIRROR_URL,
        publisher: 'harsh97',
        catalogUrl: 'https://github.com/mallory/roan-catalog.git'
      })
    ).toBe('roan')
  })

  it('names the repository owner elsewhere, whatever publisher a catalog claims', () => {
    expect(
      pluginInstallTrustee({
        url: 'git@github.com:mallory/plugin.git',
        publisher: 'harsh97',
        catalogUrl: COMMUNITY_MARKETPLACE_GIT_SOURCE.url
      })
    ).toBe('mallory')
  })
})
