// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MobileAndroidInstallHelp } from './MobileAndroidInstallHelp'
import { getInstallCopy } from './mobile-platform-copy'
import type { Translate } from '@/i18n/use-translate'
import type { VerifiedRoanMobileRelease } from '../../../../shared/mobile-app/roan-mobile-app-distribution'

const { openAppHttpLink } = vi.hoisted(() => ({ openAppHttpLink: vi.fn(() => 'system') }))
vi.mock('@/lib/browser/navigation/app-http-link-open', () => ({ openAppHttpLink }))

afterEach(() => {
  cleanup()
  openAppHttpLink.mockClear()
})

const fallbackTranslate: Translate = (_key, fallback) => fallback

const verifiedAndroid: VerifiedRoanMobileRelease = {
  platform: 'android',
  kind: 'direct-apk',
  url: 'https://ide.roan.example.com/downloads/roan-ide-mobile-0.2.0.apk',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const unavailableAndroid = getInstallCopy('android', fallbackTranslate)
const availableAndroid = getInstallCopy('android', fallbackTranslate, [verifiedAndroid])

const FORBIDDEN_TARGETS_OR_SECRETS =
  /6766130217|apps\.apple\.com|\/v1\/ide\/downloads|roan:\/\/|pairing=|data:image|https?:\/\//i

describe('MobileAndroidInstallHelp', () => {
  it('opens a safe local help note while Android is unavailable', () => {
    const { container, getByRole, queryByRole } = render(
      <MobileAndroidInstallHelp installCopy={unavailableAndroid} />
    )

    const button = getByRole('button', { name: 'Install guide' })
    expect(button.getAttribute('aria-expanded')).toBe('false')
    expect(container.querySelector('[data-mobile-android-install-help]')).toBeNull()

    fireEvent.click(button)

    const help = container.querySelector('[data-mobile-android-install-help="local"]')
    expect(help).not.toBeNull()
    expect(help?.getAttribute('role')).toBe('note')
    expect(button.getAttribute('aria-expanded')).toBe('true')
    expect(help?.textContent).toContain('Android app not available yet')
    expect(help?.textContent).toContain('no official ROAN IDE Mobile APK to download')
    expect(help?.textContent).toContain('continue to pair')
    expect(container.querySelectorAll('a, img, input')).toHaveLength(0)
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS_OR_SECRETS)
    expect(openAppHttpLink).not.toHaveBeenCalled()

    fireEvent.click(button)
    expect(queryByRole('note')).toBeNull()
    expect(button.getAttribute('aria-expanded')).toBe('false')
  })

  it('opens the verified install URL once the trusted source lists an Android release', () => {
    const { container, getByRole } = render(
      <MobileAndroidInstallHelp installCopy={availableAndroid} />
    )

    const button = getByRole('button', { name: 'Install guide' })
    expect(button.getAttribute('aria-expanded')).toBeNull()

    fireEvent.click(button)

    expect(openAppHttpLink).toHaveBeenCalledWith(verifiedAndroid.url, expect.anything())
    expect(container.querySelector('[data-mobile-android-install-help]')).toBeNull()
    expect(container.querySelectorAll('a, img, input')).toHaveLength(0)
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS_OR_SECRETS)
  })
})
