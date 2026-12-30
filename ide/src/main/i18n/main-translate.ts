import type { i18n as I18nInstance } from 'i18next'
import { createRoanI18n } from '../../shared/i18n/roan-i18n-instance'
import type { SupportedUiLocale } from '../../shared/i18n/ui-locale'

// English uses caller fallbacks; load only the selected non-English catalog after startup.
const LAZY_LOCALE_LOADERS: Record<
  Exclude<SupportedUiLocale, 'en'>,
  () => Promise<{ default: Record<string, unknown> }>
> = {
  de: () => import('../../renderer/src/i18n/locales/de.json'),
  es: () => import('../../renderer/src/i18n/locales/es.json'),
  fr: () => import('../../renderer/src/i18n/locales/fr.json'),
  ja: () => import('../../renderer/src/i18n/locales/ja.json'),
  ko: () => import('../../renderer/src/i18n/locales/ko.json'),
  pt: () => import('../../renderer/src/i18n/locales/pt.json'),
  ru: () => import('../../renderer/src/i18n/locales/ru.json'),
  tr: () => import('../../renderer/src/i18n/locales/tr.json'),
  zh: () => import('../../renderer/src/i18n/locales/zh.json'),
  'zh-Hant': () => import('../../renderer/src/i18n/locales/zh-Hant.json')
}
const LAZY_LOCALE_LOADER_MAP = new Map<string, () => Promise<{ default: Record<string, unknown> }>>(
  Object.entries(LAZY_LOCALE_LOADERS)
)

// Initializes synchronously, so startup dialogs can translate before settings load.
const roanI18n = createRoanI18n({
  loadCatalog: (language) => LAZY_LOCALE_LOADER_MAP.get(language)?.().then((mod) => mod.default),
  englishResources: {}
})

export const mainI18n: I18nInstance = roanI18n.i18n
export const translateMain = roanI18n.translate
export const setMainPluginLanguagePacks = roanI18n.setPluginLanguagePacks

let languageGeneration = 0

// Keep this module usable in plain Node. A newer selection supersedes any pending catalog load.
export async function setMainResourceLanguage(language: string): Promise<string> {
  const request = ++languageGeneration
  const locale = roanI18n.resolveResourceLanguage(language)
  if (mainI18n.language !== locale) {
    await mainI18n.loadLanguages(locale)
    if (request !== languageGeneration) {
      return mainI18n.language
    }
    await mainI18n.changeLanguage(locale)
  }
  return locale
}
