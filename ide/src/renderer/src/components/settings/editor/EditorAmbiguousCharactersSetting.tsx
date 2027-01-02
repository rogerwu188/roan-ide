import type { GlobalSettings } from '../../../../../shared/settings/global-settings-types'
import { useTranslate } from '@/i18n/use-translate'
import { SearchableSetting } from '../section-layout/SearchableSetting'
import { SettingsSwitchRow } from '../form-controls/SettingsFormControls'
export function EditorAmbiguousCharactersSetting({
  settings,
  updateSettings
}: {
  settings: GlobalSettings
  updateSettings: (updates: Partial<GlobalSettings>) => void
}) {
  const t = useTranslate()
  const ambiguousTitle = t('ambiguousNotice.title', 'Highlight ambiguous characters')
  const ambiguousCopy = t('ambiguousNotice.copy', 'Outline letters that look alike in code.')
  return (
    <SearchableSetting
      id="editor-ambiguous-characters"
      title={ambiguousTitle}
      description={ambiguousCopy}
    >
      <SettingsSwitchRow
        label={ambiguousTitle}
        description={ambiguousCopy}
        ariaLabel={ambiguousTitle}
        checked={settings.editorHighlightAmbiguousCharacters !== false}
        onChange={() =>
          updateSettings({
            editorHighlightAmbiguousCharacters:
              settings.editorHighlightAmbiguousCharacters === false
          })
        }
      />
    </SearchableSetting>
  )
}
