import { describe, expect, it } from 'vitest'
import { pluginInstallTrustee } from './plugin-repository-link'

const MIRROR_URL = 'https://ide.roan.life-community-mirror.git'

describe('pluginInstallTrustee', () => {
  it('names the publisher of a community plugin mirrored in ROAN IDE’s organization (#50922)', () => {
    expect(
      pluginInstallTrustee({
        url: MIRROR_URL,
        publisher: 'harsh97',
        catalogUrl: 'https://ide.roan.life-community-plugins.git'
      })
    ).toBe('harsh97')
  })

  it('names the repository owner for an ROAN IDE repository listed by any other catalog', () => {
    expect(
      pluginInstallTrustee({
        url: MIRROR_URL,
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
        catalogUrl: 'https://ide.roan.life-community-plugins.git'
      })
    ).toBe('mallory')
  })
})
