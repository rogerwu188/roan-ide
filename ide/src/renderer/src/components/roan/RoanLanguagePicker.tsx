import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import { selectUiLanguage, showLanguageSelectionError } from '../languages/language-selection'
import { UI_LANGUAGE_NATIVE_NAMES } from '../../../../shared/i18n/ui-language'

const languages = ['zh', 'en', 'ko', 'es'] as const

export function RoanLanguagePicker(): React.JSX.Element {
  const t = useTranslate()
  const locale = useIntlLocale()
  return (
    <div
      role="group"
      aria-label={t('settings.appearance.language.title', 'Language')}
      className="flex flex-wrap items-center justify-center gap-1 text-xs"
    >
      {languages.map((language) => (
        <button
          key={language}
          type="button"
          lang={language}
          aria-pressed={locale === language}
          className="rounded px-1.5 py-1 text-muted-foreground hover:bg-accent aria-pressed:bg-accent aria-pressed:text-foreground"
          onClick={() => void selectUiLanguage(language).catch(showLanguageSelectionError)}
        >
          {language === 'zh'
            ? UI_LANGUAGE_NATIVE_NAMES.zh.split('（')[0]
            : UI_LANGUAGE_NATIVE_NAMES[language]}
        </button>
      ))}
    </div>
  )
}
