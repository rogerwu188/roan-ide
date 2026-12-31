import { useTranslate } from '@/i18n/use-translate'
import { translate } from '@/i18n/i18n'
import { useEffect } from 'react'
import { create } from 'zustand'
import { Switch } from '../../ui/switch'
import { Button } from '../../ui/button'

type Preference = { enabled: boolean | null; saving: boolean; error: string | null }

export const useMarketplacePreference = create<Preference>(() => ({
  enabled: null,
  saving: false,
  error: null
}))

let generation = 0

async function syncPreference(choice?: boolean): Promise<void> {
  if (useMarketplacePreference.getState().saving) {
    return
  }
  const request = ++generation
  const saving = choice !== undefined
  useMarketplacePreference.setState({ saving, error: null })
  try {
    const settings = saving
      ? await window.api.roan.updateSettings({ pluginMarketplaceEnabled: choice })
      : await window.api.roan.getSettings()
    if (generation === request) {
      useMarketplacePreference.setState({
        enabled: settings.pluginMarketplaceEnabled === true,
        saving: false
      })
    }
  } catch {
    if (generation === request) {
      useMarketplacePreference.setState({
        ...(!saving ? { enabled: null } : {}),
        saving: false,
        error: saving
          ? translate('roan.couldntSaveTryAgain', 'Couldn’t save. Try again.')
          : translate('roan.cantReadMarketplaceSettings', 'Can’t read marketplace settings')
      })
    }
  }
}

export function MarketplaceAccess({ onBrowse }: { onBrowse?: () => void }): React.JSX.Element {
  const t = useTranslate()

  const { enabled, saving, error } = useMarketplacePreference()
  useEffect(() => {
    const read = (): void => void syncPreference()
    read()
    window.addEventListener('focus', read)
    const unsubscribe = window.api.roan.onAuthChanged(() => {
      generation++
      useMarketplacePreference.setState({ enabled: null, saving: false, error: null })
      read()
    })
    return () => {
      unsubscribe()
      window.removeEventListener('focus', read)
    }
  }, [])
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
      <div className="min-w-0 flex-1 basis-44 text-xs text-foreground">
        {t('roan.pluginMarketplace', 'Plugin marketplace')}
        <p className="mt-1 text-muted-foreground" role="status">
          {enabled === null
            ? error
              ? ''
              : t('roan.loadingSettings', 'Loading settings…')
            : enabled
              ? t(
                  'roan.browseTheThirdPartyOrcaCatalogNothingInstalls',
                  'Browse the third-party Orca catalog. Nothing installs automatically.'
                )
              : t(
                  'roan.offEnableToBrowseTheOrcaCatalogBuilt',
                  'Off. Enable to browse the Orca catalog. Built-in features are unaffected.'
                )}
        </p>
        {error ? (
          <p className="text-destructive" role="alert">
            {error}
          </p>
        ) : null}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        {error ? (
          <Button size="xs" variant="outline" onClick={() => void syncPreference()}>
            {t('roan.reload', 'Reload')}
          </Button>
        ) : null}
        {onBrowse ? (
          <Button type="button" size="xs" variant="outline" onClick={onBrowse}>
            {t('roan.viewPlugins', 'View plugins')}
          </Button>
        ) : null}
        <Switch
          aria-label={t('roan.pluginMarketplace', 'Plugin marketplace')}
          disabled={enabled === null || saving}
          checked={enabled === true}
          onCheckedChange={(next) => void syncPreference(next)}
        />
      </div>
    </div>
  )
}
