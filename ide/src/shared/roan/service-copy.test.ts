import { expect, it } from 'vitest'
import { englishTranslate } from '../i18n/english-translate'
import { resolveUiLocale } from '../i18n/ui-locale'
import { preferredDictationLanguage } from '../speech/models/dictation-language'
import { serviceError, serviceText } from './service-copy'

it.each([
  ['es-MX', 'es'],
  ['zh-TW', 'zh'],
  ['ko-KR', 'ko'],
  ['en-GB', 'en'],
  ['de-DE', 'en'],
  ['xx', 'en']
])('resolves system language %s independently of manual choices', (language, expected) => {
  expect(resolveUiLocale('system', language)).toBe(expected)
  expect(resolveUiLocale('de', language)).toBe('de')
})

it.each(['es', 'zh', 'ko', 'en'])(
  'follows %s for default dictation and keeps an explicit language',
  (language) => {
    expect(preferredDictationLanguage('auto', language)).toBe(language)
    expect(preferredDictationLanguage(undefined, language)).toBe(language)
    expect(preferredDictationLanguage('fr', language)).toBe('fr')
  }
)

it('translates only recognized service codes and leaves unknown codes to the text fallback', () => {
  expect(serviceError('PROJECT_FORBIDDEN', englishTranslate)).toContain('Check your access')
  expect(serviceError('PROJECT_FORBIDDEN', (key) => key)).toMatch(/^roan\./)
  expect(serviceError('FUTURE_CODE', englishTranslate)).toBe('')
  expect(serviceError('toString', englishTranslate)).toBe('')
})

it('selects English service fields outside Chinese without changing the payload', () => {
  const data = Object.freeze({
    note: '服务消息',
    note_en: 'Service message',
    title: '项目名',
    error_msg: '原文',
    error_msg_en: '  '
  })
  expect(serviceText(data, 'note', 'zh')).toBe('服务消息')
  for (const language of ['en', 'es', 'ko', 'fr']) {
    expect(serviceText(data, 'note', language)).toBe('Service message')
    expect(serviceText(data, 'error_msg', language)).toBe('原文')
  }
  expect(data.title).toBe('项目名')
})
