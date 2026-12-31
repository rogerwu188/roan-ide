import { SearchableSetting } from '../section-layout/SearchableSetting'
import { SettingsGroup } from '../section-layout/SettingsGroup'
import { SettingsSwitchRow } from '../form-controls/SettingsFormControls'
import { PhoneConversation } from '../../mobile/PhoneConversation'
import type { SettingsHostScope } from '../host-scope/settings-host-scope'
import { getMobileSidebarShortcutSearchEntry } from './mobile-settings-search'
import { useTranslate } from '@/i18n/use-translate'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { appStoreActions } from '@/store/actions'
import type { VerifiedRoanMobileRelease } from '../../../../../shared/mobile-app/roan-mobile-app-distribution'

export function MobileSettingsPane(_props: {
  hostScope?: SettingsHostScope
  installReleases?: readonly VerifiedRoanMobileRelease[]
}): React.JSX.Element {
  const t = useTranslate()
  const showMobileButton = useAppStoreKey(
    'settings',
    (settings) => settings?.showMobileButton === true
  )
  const updateSettings = appStoreActions.updateSettings

  return (
    <div className="space-y-6">
      <PhoneConversation />
      <SettingsGroup>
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
    </div>
  )
}
