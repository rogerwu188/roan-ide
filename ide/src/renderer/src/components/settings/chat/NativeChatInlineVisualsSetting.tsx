import type { GlobalSettings } from '../../../../../shared/settings/global-settings-types'
import { useTranslate } from '@/i18n/use-translate'
import { SettingsSwitchRow } from '../form-controls/SettingsFormControls'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { matchesSettingsSearch } from '../search/settings-search'
import { SearchableSetting } from '../section-layout/SearchableSetting'
import { SettingsGroup } from '../section-layout/SettingsGroup'
import { getChatInlineVisualsSearchEntry } from './chat-inline-visuals-search'

type NativeChatInlineVisualsSettingProps = {
  settings: GlobalSettings
  updateSettings: (updates: Partial<GlobalSettings>) => void
  forceVisible?: boolean
}

export function NativeChatInlineVisualsSetting({
  settings,
  updateSettings,
  forceVisible = false
}: NativeChatInlineVisualsSettingProps): React.JSX.Element | null {
  const t = useTranslate()
  const enabled = settings.nativeChatInlineVisuals !== false
  const entry = getChatInlineVisualsSearchEntry()
  const links = {
    title: t('chatNumberLinks.title', 'Link issue numbers in chat'),
    description: t(
      'chatNumberLinks.description',
      'Open references like #123 in the current GitHub project.'
    )
  }
  const query = useAppStoreKey('settingsSearchQuery')
  // Skip the whole group, not just its row, so a filtered-out row leaves no empty slot.
  if (!forceVisible && !matchesSettingsSearch(query, [entry, links])) {
    return null
  }
  return (
    <SettingsGroup>
      <SearchableSetting
        {...entry}
        id="chat-inline-visuals"
        forceVisible={forceVisible}
        className="max-w-none"
      >
        <SettingsSwitchRow
          label={entry.title}
          description={entry.description}
          checked={enabled}
          ariaLabel={t(
            'components.settings.nativeChat.inlineVisualsToggleLabel',
            'Toggle inline visuals'
          )}
          onChange={() => updateSettings({ nativeChatInlineVisuals: !enabled })}
        />
      </SearchableSetting>
      <SearchableSetting {...links} id="chat-number-links" forceVisible={forceVisible}>
        <SettingsSwitchRow
          label={links.title}
          description={links.description}
          ariaLabel={links.title}
          checked={settings.nativeChatNumberLinks !== false}
          onChange={() =>
            updateSettings({ nativeChatNumberLinks: settings.nativeChatNumberLinks === false })
          }
        />
      </SearchableSetting>
    </SettingsGroup>
  )
}
