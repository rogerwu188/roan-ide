import { SearchableSetting } from '../section-layout/SearchableSetting'
import { SettingsGroup } from '../section-layout/SettingsGroup'
import { SettingsSwitchRow } from '../form-controls/SettingsFormControls'
import { MobilePane } from './MobilePane'
import { RemoteMobilePairingPane } from './pairing/RemoteMobilePairingPane'
import { SettingsHostScopeUnavailableNotice } from '../host-scope/SettingsHostScopePicker'
import {
  LOCAL_SETTINGS_HOST_SCOPE,
  type SettingsHostScope
} from '../host-scope/settings-host-scope'
import { isPairedWebClientWindow } from '@/app-shell/chrome/desktop-window-chrome'
import {
  getMobileOverviewSearchEntry,
  getMobileSidebarShortcutSearchEntry
} from './mobile-settings-search'
import { useTranslate } from '@/i18n/use-translate'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { MobileRelayBetaNotice } from '../../mobile/pairing/MobileRelayBetaNotice'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'
import { appStoreActions } from '@/store/actions'
import { MobileInstallUnavailableNotice } from '../../mobile/MobileInstallUnavailableNotice'
import { getInstallCopy } from '../../mobile/mobile-platform-copy'
import type { Platform } from '../../mobile/MobileHero'
import {
  ROAN_VERIFIED_MOBILE_RELEASES,
  type VerifiedRoanMobileRelease
} from '../../../../../shared/mobile-app/roan-mobile-app-distribution'

export function MobileSettingsPane({
  hostScope = LOCAL_SETTINGS_HOST_SCOPE,
  installReleases = ROAN_VERIFIED_MOBILE_RELEASES
}: {
  hostScope?: SettingsHostScope
  /** Test seam: defaults to the single trusted mobile release list. */
  installReleases?: readonly VerifiedRoanMobileRelease[]
}): React.JSX.Element {
  const t = useTranslate()
  const iosInstall = getInstallCopy('ios', t, installReleases)
  const androidInstall = getInstallCopy('android', t, installReleases)
  const anyInstallAvailable = iosInstall.available || androidInstall.available
  const unavailablePlatforms: Platform[] = []
  if (!iosInstall.available) {
    unavailablePlatforms.push('ios')
  }
  if (!androidInstall.available) {
    unavailablePlatforms.push('android')
  }
  const showMobileButton = useAppStoreKey(
    'settings',
    (settings) => settings?.showMobileButton === true
  )
  const updateSettings = appStoreActions.updateSettings
  const remoteEnvironmentId =
    hostScope.target.kind === 'environment' && !isPairedWebClientWindow()
      ? hostScope.target.environmentId
      : null

  return (
    <div className="space-y-10">
      <SettingsGroup>
        <SearchableSetting
          title={t('auto.components.settings.MobileSettingsPane.e7a3ae8c4e', 'Mobile')}
          description={t(
            'auto.components.settings.MobileSettingsPane.174f4a3c6d',
            'Control terminals and agents from your phone.'
          )}
          keywords={getMobileOverviewSearchEntry().keywords}
          className="py-3"
        >
          <div className="space-y-2 text-xs text-muted-foreground">
            {anyInstallAvailable ? (
              <p>
                {t(
                  'auto.components.settings.MobileSettingsPane.installIntro',
                  'Install ROAN IDE Mobile from the'
                )}{' '}
                {iosInstall.available ? (
                  <button
                    type="button"
                    onClick={(event) => openAppHttpLink(iosInstall.url, { event })}
                    className="cursor-pointer underline underline-offset-2 hover:text-foreground"
                  >
                    {iosInstall.sourceLabel}
                  </button>
                ) : null}
                {iosInstall.available && androidInstall.available ? ' · ' : null}
                {androidInstall.available ? (
                  <button
                    type="button"
                    onClick={(event) => openAppHttpLink(androidInstall.url, { event })}
                    className="cursor-pointer underline underline-offset-2 hover:text-foreground"
                  >
                    {androidInstall.sourceLabel}
                  </button>
                ) : null}
                {t('auto.components.settings.MobileSettingsPane.installOutro', ', then pair below.')}
              </p>
            ) : null}
            {unavailablePlatforms.length > 0 ? (
              <MobileInstallUnavailableNotice platforms={unavailablePlatforms} />
            ) : null}
            <MobileRelayBetaNotice />
          </div>
        </SearchableSetting>

        <SearchableSetting
          title={t(
            'auto.components.settings.MobileSettingsPane.49089c92b3',
            'Show ROAN IDE Mobile button'
          )}
          description={t(
            'auto.components.settings.MobileSettingsPane.682293cadf',
            'Show the ROAN IDE Mobile button at the top of the left sidebar.'
          )}
          keywords={getMobileSidebarShortcutSearchEntry().keywords}
        >
          {/* Why: the in-page removal toast points users to Settings > Mobile. */}
          <SettingsSwitchRow
            label={t(
              'auto.components.settings.MobileSettingsPane.49089c92b3',
              'Show ROAN IDE Mobile button'
            )}
            description={t(
              'auto.components.settings.MobileSettingsPane.d4f2b65f30',
              'Show the ROAN IDE Mobile shortcut in the sidebar.'
            )}
            checked={showMobileButton}
            onChange={() => updateSettings({ showMobileButton: !showMobileButton })}
          />
        </SearchableSetting>
      </SettingsGroup>

      <SettingsGroup>
        {remoteEnvironmentId !== null ? (
          !hostScope.available ? (
            <div className="py-4">
              <SettingsHostScopeUnavailableNotice />
            </div>
          ) : (
            <RemoteMobilePairingPane
              key={remoteEnvironmentId}
              environmentId={remoteEnvironmentId}
            />
          )
        ) : (
          <MobilePane />
        )}
      </SettingsGroup>
    </div>
  )
}
