// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HeroIntro } from './MobileHeroIntro'
import type { VerifiedRoanMobileRelease } from '../../../../shared/mobile-app/roan-mobile-app-distribution'

afterEach(() => cleanup())

const verifiedAndroid: VerifiedRoanMobileRelease = {
  platform: 'android',
  kind: 'direct-apk',
  url: 'https://ide.roan.example.com/downloads/roan-ide-mobile-0.2.0.apk',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const verifiedIos: VerifiedRoanMobileRelease = {
  platform: 'ios',
  kind: 'app-store',
  url: 'https://apps.apple.com/app/roan-ide-mobile/id6500000001',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const FORBIDDEN_TARGETS = /6766130217|apps\.apple\.com|\/v1\/ide\/downloads|data:image/i

describe('Mobile page intro', () => {
  it('replaces the availability badges with the short notice and expandable help for both platforms', () => {
    const onStart = vi.fn()
    const { container, getByRole, getByText, queryByText } = render(<HeroIntro onStart={onStart} />)

    expect(container.querySelector('[data-mobile-install-unavailable="ios,android"]')).not.toBeNull()
    expect(queryByText('Available on')).toBeNull()
    expect(getByText('No official ROAN IDE Mobile app for iOS or Android yet')).not.toBeNull()
    expect(
      getByText('Don’t scan with other apps. Already have a compatible client? Continue to pair.')
    ).not.toBeNull()
    expect(container.querySelector('details summary')?.textContent).toBe('Other ways to use ROAN')
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS)

    fireEvent.click(getByRole('button', { name: /Get started/ }))
    expect(onStart).toHaveBeenCalledTimes(1)
  })

  it('shows only the platforms with a trusted release and notes the rest', () => {
    const { container, queryByText } = render(
      <HeroIntro onStart={vi.fn()} installReleases={[verifiedAndroid]} />
    )

    expect(queryByText('Available on')).not.toBeNull()
    expect(container.textContent).toContain('Android')
    expect(container.querySelector('[data-mobile-install-unavailable="ios"]')).not.toBeNull()
    expect(queryByText('No official ROAN IDE Mobile app for iOS yet')).not.toBeNull()
    expect(queryByText('Android', { selector: '.mp-platform-badge' })).not.toBeNull()
  })

  it('returns to the normal availability badges when both platforms are verified', () => {
    const { container, queryByText } = render(
      <HeroIntro onStart={vi.fn()} installReleases={[verifiedIos, verifiedAndroid]} />
    )

    expect(queryByText('Available on')).not.toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable]')).toBeNull()
  })
})
