import { afterEach, expect, it, vi } from 'vitest'
import { mkdtemp, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import {
  browseOnlyListing,
  isSiteCatalog,
  siteCatalogSource
} from '../../shared/plugins/catalog/plugin-marketplace'
import { PluginMarketplaceService } from '../plugins/catalog/plugin-marketplace-service'
import { fetchPluginInstallStats } from '../plugins/catalog/plugin-install-stats-service'
import { fetchPluginKillList } from '../plugins/catalog/plugin-kill-list-service'
import { fetchChangelog } from '../updater/releases/updater-changelog'

const origin = 'https://team.test'
vi.mock('./site-account', () => ({
  siteAccount: async () => ({ baseUrl: 'https://team.test', current: () => true }),
  siteUrl: (base: string, path: string) => new URL(path, base)
}))
afterEach(() => vi.unstubAllGlobals())

it('uses public site documents without credentials and keeps the cached catalog offline', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'site-catalog-'))
  const release = {
    version: '1.2.0',
    minimumRoan: '1.0.0',
    execution: 'data',
    commit: 'a'.repeat(40),
    contentHash: 'b'.repeat(64)
  }
  const entry = {
    id: 'sample.theme',
    source: { kind: 'git', url: origin + '/theme.git', ref: 'main' },
    releases: [release]
  }
  const fetcher = vi.fn(async () =>
    Response.json({ catalogVersion: 2, owner: 'roan', name: 'ROAN IDE', plugins: [entry] })
  )
  vi.stubGlobal('fetch', fetcher)
  try {
    const service = new PluginMarketplaceService({
      pluginsDataDir: directory,
      siteOrigin: () => origin,
      canBrowse: () => true
    })
    const source = await service.seedOfficialSource()
    expect(fetcher).toHaveBeenCalledWith(
      origin + '/v1/plugins/catalog.json',
      expect.objectContaining({ redirect: 'error', credentials: 'omit' })
    )
    expect((await service.findPlugin(source.id, entry.id))?.release?.version).toBe('1.2.0')
    fetcher.mockResolvedValue(new Response(null, { status: 404 }))
    expect((await service.refreshSource(source.id)).error).toBeUndefined()
    expect(await service.listPlugins()).toHaveLength(1)
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
})
it('parses counts and safety entries and drops offsite advisories', async () => {
  const generatedAt = '2025-01-01T00:00:00Z'
  const fetcher = vi.fn(async () =>
    Response.json({ schemaVersion: 1, generatedAt, plugins: { 'sample.theme': { installs: 8 } } })
  )
  expect((await fetchPluginInstallStats(fetcher)).installs).toEqual({ 'sample.theme': 8 })
  expect(fetcher).toHaveBeenCalledWith(origin + '/v1/plugins/stats.json', expect.anything())
  fetcher.mockResolvedValue(
    Response.json({
      version: 1,
      generatedAt,
      plugins: [{ pluginKey: 'sample.theme', reason: 'test', advisoryUrl: 'https://other.test' }]
    })
  )
  expect((await fetchPluginKillList(fetcher)).plugins).toEqual([
    { pluginKey: 'sample.theme', reason: 'test' }
  ])
  expect(fetcher).toHaveBeenCalledWith(origin + '/v1/plugins/kill-list.json', expect.anything())
})
it('shows text-only release notes and falls back to the local update card', async () => {
  const fetcher = vi.fn(async () =>
    Response.json([
      { version: '2', title: 'New', description: 'Notes', releaseNotesUrl: 'https://other.test' },
      { version: '1' }
    ])
  )
  vi.stubGlobal('fetch', fetcher)
  expect(await fetchChangelog('2', '1')).toEqual({
    release: { title: 'New', description: 'Notes', releaseNotesUrl: origin + '/v1/changelog#v2' },
    releasesBehind: 1
  })
  fetcher.mockResolvedValue(new Response(null, { status: 404 }))
  expect(await fetchChangelog('2', '1')).toBeNull()
})

it('handles older listings without an address and limits site downloads to the selected origin', () => {
  const source = { url: origin + '/repo.git' }
  const marketplaceUrl = siteCatalogSource(origin).url
  expect(isSiteCatalog(undefined)).toBe(false)
  expect(browseOnlyListing({ source })).toBe(false)
  expect(browseOnlyListing({ marketplaceUrl, source })).toBe(false)
  expect(
    browseOnlyListing({ marketplaceUrl, source: { url: 'https://other.test/repo.git' } })
  ).toBe(true)
})
