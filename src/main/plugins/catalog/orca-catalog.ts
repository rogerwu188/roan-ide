import { z } from 'zod'
import { pluginCatalogSchema } from '../../../shared/plugins/catalog/plugin-catalog'
import {
  OFFICIAL_MARKETPLACE_GIT_SOURCE,
  PLUGIN_MARKETPLACE_ENTRY_LIMIT,
  isReservedPluginIdentity,
  type PluginMarketplace
} from '../../../shared/plugins/catalog/plugin-marketplace'

export const ORCA_INDEX = 'orca-catalog.json'

// Orca v2 uses minimumOrca and orca-plugin.json. Adapt listing metadata only, never install bytes.
export function parseOrcaCatalog(raw: unknown): PluginMarketplace {
  const release = z.looseObject({ minimumOrca: z.string() }).transform((record) => ({
    ...record,
    minimumRoan: record.minimumOrca,
    images: undefined
  }))
  const entry = z.looseObject({ releases: z.array(release.optional().catch(undefined)) })
  const catalog = z
    .looseObject({
      catalogVersion: z.literal(2),
      name: z.string(),
      owner: z.literal('stablyai'),
      plugins: z.array(entry.optional().catch(undefined)).max(PLUGIN_MARKETPLACE_ENTRY_LIMIT)
    })
    .pipe(pluginCatalogSchema)
    .parse(raw)
  const plugins = catalog.plugins.filter(
    ({ id, source }) =>
      id.startsWith('stablyai.') &&
      !isReservedPluginIdentity(id) &&
      source.url === OFFICIAL_MARKETPLACE_GIT_SOURCE.url &&
      source.ref === OFFICIAL_MARKETPLACE_GIT_SOURCE.ref
  )
  if (!plugins.length) {
    throw new Error('Orca 目录没有可识别的条目')
  }
  return { name: 'Orca（第三方）', owner: catalog.owner, plugins }
}
