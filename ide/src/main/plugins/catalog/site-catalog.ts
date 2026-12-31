import { createHash } from 'node:crypto'
import { pluginCatalogSchema } from '../../../shared/plugins/catalog/plugin-catalog'
import {
  isReservedPluginIdentity,
  siteCatalogSource,
  type PluginMarketplaceGitSource
} from '../../../shared/plugins/catalog/plugin-marketplace'
import { readSiteDocument } from '../../roan/site-document'
import type { PluginMarketplaceFetchResult } from './plugin-marketplace-fetch'

export async function fetchSiteCatalog(
  source: PluginMarketplaceGitSource
): Promise<PluginMarketplaceFetchResult> {
  const { json, baseUrl } = await readSiteDocument('/v1/plugins/catalog.json', 16 * 1024 * 1024)
  const expected = siteCatalogSource(baseUrl)
  if (source.url !== expected.url || source.ref !== expected.ref) throw new Error('Site changed')
  const { name, owner, plugins } = pluginCatalogSchema.parse(json)
  // A site cannot claim built-in publisher trust or point the image reader at the legacy Git index.
  const entries = plugins
    .filter((entry) => !isReservedPluginIdentity(entry.id))
    .map((entry) => ({
      ...entry,
      releases: entry.releases.map(({ images: _images, ...release }) => release)
    }))
  const marketplace = { name, owner, plugins: entries }
  return {
    marketplace,
    marketplaceCommit: createHash('sha256')
      .update(JSON.stringify([baseUrl, marketplace]))
      .digest('hex')
  }
}
