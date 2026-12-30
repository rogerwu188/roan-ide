import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { it } from 'vitest'
import { isOfficialMarketplaceGitSource } from '../../../shared/plugins/catalog/plugin-marketplace'
import { pluginInstallTrustError } from '../installation/plugin-install-trust'
import { parseOrcaCatalog } from './orca-catalog'
import { allowsTeamCatalogSource, isOfficialPluginChannel } from './plugin-marketplace-team-policy'
import { PluginMarketplaceService } from './plugin-marketplace-service'
import { PluginMarketplaceStore } from './plugin-marketplace-store'

const source = {
  kind: 'git',
  url: 'https://github.com/stablyai/orca-plugins.git',
  ref: 'main'
} as const
const release = {
  name: 'Night',
  version: '1.0.0',
  minimumOrca: '1.4.245',
  execution: 'data',
  commit: 'a'.repeat(40),
  contentHash: '1'.repeat(64)
}
const theme = {
  id: 'stablyai.orca-night',
  source: { ...source, path: 'plugins/night' },
  categories: ['themes', 'official'],
  releases: [release]
}
const index = { name: 'Orca', owner: 'stablyai', catalogVersion: 2, plugins: [theme] }

it('accepts only upstream v2 metadata and grants no ROAN publisher rights', () => {
  assert.throws(() => parseOrcaCatalog({ ...index, catalogVersion: 3 }))
  assert.throws(() => parseOrcaCatalog({ ...index, owner: 'roan' }))
  const plugins = [
    { ...theme, id: 'roan.night' },
    { ...theme, id: 'stablyai.roan-night' },
    { ...theme, source: { ...source, url: 'https://example.org/fake.git' } },
    { ...theme, releases: [{ ...release, minimumOrca: undefined, minimumRoan: '1.0.0' }] },
    { ...theme, releases: [{ ...release, commit: 'main' }] }
  ]
  for (const invalid of plugins) {
    assert.throws(() => parseOrcaCatalog({ ...index, plugins: [invalid] }))
  }
  assert.equal(isOfficialMarketplaceGitSource(source.url), false)
  assert.ok(
    pluginInstallTrustError('roan.night', {
      kind: 'marketplace',
      marketplace: { url: source.url, ref: 'main', resolvedCommit: release.commit },
      plugin: { url: 'https://github.com/roan/night.git', ref: 'main' }
    })
  )
})

it('does not elevate the upstream index to a trusted team channel', () => {
  assert.equal(isOfficialPluginChannel(source), false)
  for (const flag of ['plugins.official', 'plugins.memberSources', 'desktop.plugins'] as const) {
    assert.equal(
      allowsTeamCatalogSource(source, { flags: { [flag]: false }, refreshedAt: 1 }),
      false
    )
  }
})

it('keeps the opt-in index out of install, update, and unsolicited suggestion lookups', async () => {
  const pluginsDataDir = await mkdtemp(join(tmpdir(), 'roan-orca-'))
  try {
    let enabled = false
    let reads = 0
    const marketplace = new PluginMarketplaceService({
      pluginsDataDir,
      canBrowse: () => enabled,
      fetcher: async (registered) => {
        reads++
        assert.deepEqual(registered.source, source)
        return { marketplace: parseOrcaCatalog(index), marketplaceCommit: 'b'.repeat(40) }
      }
    })
    await assert.rejects(marketplace.seedOfficialSource())
    assert.deepEqual(await marketplace.listSources(), [])
    enabled = true
    const registered = await marketplace.seedOfficialSource()
    assert.equal(registered.official, false)
    const [listing] = await marketplace.listPlugins(true)
    assert.ok(listing)
    assert.equal(listing.pluginKey, theme.id)
    assert.equal(listing.official, false)
    assert.equal(listing.bundled, false)
    assert.equal(listing.release?.minimumRoan, '1.4.245')
    assert.deepEqual(await marketplace.listCachedPlugins(), [])
    assert.deepEqual(await marketplace.listPlugins(), [])
    assert.equal(await marketplace.findPlugin(registered.id, theme.id), null)
    enabled = false
    await assert.rejects(marketplace.seedOfficialSource())
    assert.deepEqual(await marketplace.listPlugins(true), [])
    await marketplace.refreshSource(registered.id)
    assert.equal(reads, 1)
    enabled = true
    assert.equal((await marketplace.listPlugins(true)).length, 1)
  } finally {
    await rm(pluginsDataDir, { recursive: true, force: true })
  }
})

it('retires only the broken default and keeps unrelated sources across offline retries', async () => {
  const pluginsDataDir = await mkdtemp(join(tmpdir(), 'roan-orca-retry-'))
  try {
    const old = new PluginMarketplaceStore(pluginsDataDir)
    const custom = { ...source, url: 'https://example.org/custom.git' }
    await old.addSource(custom)
    await old.addSource({ ...source, url: 'https://github.com/stablyai/orca-plugins.git' })
    let online = false
    const marketplace = new PluginMarketplaceService({
      pluginsDataDir,
      canBrowse: () => true,
      fetcher: async () => {
        if (!online) {
          throw new Error('offline')
        }
        return { marketplace: parseOrcaCatalog(index), marketplaceCommit: 'b'.repeat(40) }
      }
    })
    const first = await marketplace.seedOfficialSource()
    assert.ok(first.error)
    assert.equal(first.marketplace, null)
    assert.deepEqual(
      (await marketplace.listSources()).map((s) => s.source),
      [custom, source]
    )
    online = true
    assert.equal((await marketplace.refreshSource(first.id)).error, undefined)
    online = false
    const stale = await marketplace.refreshSource(first.id)
    assert.ok(stale.error)
    assert.equal(stale.stale, true)
    assert.equal((await marketplace.listPlugins(true))[0]?.pluginKey, theme.id)
  } finally {
    await rm(pluginsDataDir, { recursive: true, force: true })
  }
})
