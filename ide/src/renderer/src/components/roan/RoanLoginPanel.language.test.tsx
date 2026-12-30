// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { getDefaultSettings } from '../../../../shared/roan-profiles/constants'
import { I18nProvider } from '@/i18n/I18nProvider'
import { useLanguageReadiness } from '@/i18n/language-readiness'
import { useAppStore } from '@/store'
import { RoanLoginPanel } from './RoanLoginPanel'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  useAppStore.setState(useAppStore.getInitialState(), true)
  useLanguageReadiness.setState(useLanguageReadiness.getInitialState(), true)
})

it('switches the login form and its validation message without replacing user input', async () => {
  vi.stubGlobal('api', { roan: {} })
  useAppStore.setState({
    settings: { ...getDefaultSettings('/demo'), uiLanguage: 'fr' },
    updateSettingsOrThrow: async (updates) => {
      useAppStore.setState((state) => ({
        settings: state.settings ? { ...state.settings, ...updates } : null
      }))
    }
  })
  render(
    <I18nProvider>
      <RoanLoginPanel auth={null} onAuth={() => {}} />
    </I18nProvider>
  )
  await waitFor(() => expect(useLanguageReadiness.getState().ready).toBe(true), { timeout: 6000 })
  // An upstream locale without ROAN strings uses the English default.
  const input = screen.getByLabelText('Server URL')
  fireEvent.change(input, { target: { value: 'file:///demo' } })
  fireEvent.click(screen.getByTestId('roan-web-auth'))
  const error = await screen.findByTestId('roan-login-error')
  const english = error.textContent
  expect(english).toContain('Enter a server URL')
  for (const [name, lang, label] of [
    ['中文', 'zh', '服务器地址'],
    ['한국어', 'ko', '서버 주소'],
    ['Español', 'es', 'URL del servidor'],
    ['English', 'en', 'Server URL']
  ]) {
    fireEvent.click(screen.getByRole('button', { name }))
    await waitFor(() => expect(screen.getByLabelText(label)).toBe(input), { timeout: 6000 })
    expect(useAppStore.getState().settings?.uiLanguage).toBe(lang)
    expect((input as HTMLInputElement).value).toBe('file:///demo')
    if (lang === 'en') expect(error.textContent).toBe(english)
    else expect(error.textContent).not.toBe(english)
  }
}, 30000)
