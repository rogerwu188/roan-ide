/**
 * Install rows for plugins from ROAN IDE's public catalogs, which feed the directory's install counts.
 * Anything else (private catalogs, git, local and dev installs) never reports.
 */
import { COMMUNITY_MARKETPLACE_GIT_SOURCE } from '../../shared/plugins/catalog/plugin-install-link'
import {
  isSiteCatalog,
  siteCatalogSource,
  isOfficialMarketplaceGitSource,
  isSameGitRepository
} from '../../shared/plugins/catalog/plugin-marketplace'
import type { EventProps } from '../../shared/telemetry/telemetry-event-classification'
import { telemetrySettings, track } from './client'
import { resolveConsent } from './consent'

export type PluginInstallTelemetryProps = EventProps<'plugin_installed'>
export type PluginInstallTrigger = PluginInstallTelemetryProps['trigger']
type Catalog = PluginInstallTelemetryProps['catalog']

/** The public catalog a marketplace URL names, or null for any other catalog. */
export function pluginTelemetryCatalog(marketplaceUrl: string): Catalog | null {
  if (isOfficialMarketplaceGitSource(marketplaceUrl)) {
    return 'official'
  }
  return isSameGitRepository(marketplaceUrl, COMMUNITY_MARKETPLACE_GIT_SOURCE.url)
    ? 'community'
    : null
}

export function pluginInstallKind(
  priorVersion: string | null,
  version: string
): PluginInstallTelemetryProps['kind'] {
  if (priorVersion === null) {
    return 'install'
  }
  return priorVersion === version ? 'reinstall' : 'update'
}

export function trackPluginInstalled(
  input: Omit<PluginInstallTelemetryProps, 'catalog'> & { marketplaceUrl: string }
): void {
  const { marketplaceUrl, ...rest } = input
  if (isSiteCatalog(marketplaceUrl)) {
    void reportSiteInstall(marketplaceUrl, rest.plugin_key).catch(() => undefined)
    return
  }
  const catalog = pluginTelemetryCatalog(marketplaceUrl)
  if (catalog) {
    safeTrack(() => track('plugin_installed', { ...rest, catalog }))
  }
}

async function reportSiteInstall(marketplaceUrl: string, pluginKey: string): Promise<void> {
  const telemetry = telemetrySettings()
  if (!telemetry?.optedIn || resolveConsent({ telemetry }).effective !== 'enabled') return
  const { siteAccount, siteUrl } = await import('../roan/site-account')
  const account = await siteAccount()
  if (!account || !account.current() || siteCatalogSource(account.baseUrl).url !== marketplaceUrl)
    return
  await fetch(siteUrl(account.baseUrl, '/v1/plugins/installs'), {
    method: 'POST',
    redirect: 'error',
    signal: AbortSignal.timeout(5000),
    headers: { Authorization: 'Bearer ' + account.key, 'Content-Type': 'application/json' },
    body: JSON.stringify({ pluginKey })
  })
}

function safeTrack(emit: () => void): void {
  try {
    // track() applies the consent gate and validates against the strict schema.
    emit()
  } catch {
    // Telemetry never costs an install.
  }
}
