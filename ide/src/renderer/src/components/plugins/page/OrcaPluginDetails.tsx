import { useTranslate } from '@/i18n/use-translate'
import { useState } from 'react'
import { Button } from '../../ui/button'
import type { PluginListEntry } from '../list/plugin-list-entries'
import { pluginReadmePageUrl } from '../../../../../shared/plugins/catalog/plugin-repository-link'
import {
  isSiteCatalog,
  OFFICIAL_MARKETPLACE_GIT_SOURCE
} from '../../../../../shared/plugins/catalog/plugin-marketplace'

export function OrcaPluginDetails({
  entry,
  onBack
}: {
  entry: PluginListEntry
  onBack: () => void
}): React.JSX.Element {
  const t = useTranslate()

  const [failed, setFailed] = useState(false)
  const release = entry.listing?.release
  if (entry.listing && isSiteCatalog(entry.listing.marketplaceUrl))
    return (
      <section className="space-y-3 text-sm">
        <Button size="sm" variant="outline" onClick={onBack}>
          {t('roan.backToPlugins', 'Back to plugins')}
        </Button>
        <h2 className="text-base font-semibold">{entry.name}</h2>
        <p>
          {entry.pluginKey} · {entry.version}
        </p>
        <p>{entry.description}</p>
        <p>
          {entry.listing.blockedByKillList
            ? t('roan.pluginDisabled', 'Plugin disabled')
            : t(
                'siteCatalog.external',
                'This plugin is hosted outside your site. You can view its details here.'
              )}
        </p>
      </section>
    )
  const url =
    release &&
    pluginReadmePageUrl({
      gitUrl: OFFICIAL_MARKETPLACE_GIT_SOURCE.url,
      commit: release.commit,
      path: entry.listing?.source.path
    })
  return (
    <section className="min-w-0 space-y-3 break-words text-sm text-foreground">
      <Button size="sm" variant="outline" onClick={onBack}>
        {t('roan.backToPlugins', 'Back to plugins')}
      </Button>
      <h2 className="text-base font-semibold">{entry.name}</h2>
      <p className="text-xs text-muted-foreground">
        {t('roan.thirdPartyOrcaCatalog', 'Third-party Orca catalog ·')} {entry.pluginKey} ·{' '}
        {entry.version}
      </p>
      <p>{entry.description}</p>
      <p className="text-xs text-muted-foreground">
        {t('roan.browseOnlyRequiresOrca', 'Browse only. Requires Orca')} {release?.minimumRoan}{' '}
        {t(
          'roan.orLaterTheManifestIsntCompatibleWithROAN',
          'or later. The manifest isn’t compatible with ROAN IDE.'
        )}
      </p>
      {entry.listing?.blockedByKillList ? (
        <p className="text-xs text-destructive">{t('roan.pluginDisabled', 'Plugin disabled')}</p>
      ) : url ? (
        <Button
          variant="outline"
          size="sm"
          onClick={() => void window.api.shell.openUrl(url).catch(() => setFailed(true))}
        >
          {t('roan.viewSourceOnGitHub', 'View source on GitHub')}
        </Button>
      ) : null}
      {failed ? (
        <p role="alert" className="text-xs text-destructive">
          {t('roan.cantOpenGitHub', 'Can’t open GitHub')}
        </p>
      ) : null}
    </section>
  )
}
