// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HeroFlow, type Platform, type StepIndex } from './MobileHero'
import { getInstallCopy } from './mobile-platform-copy'
import type { Translate } from '@/i18n/use-translate'
import type { VerifiedRoanMobileRelease } from '../../../../shared/mobile-app/roan-mobile-app-distribution'
import type { MobilePairingConnectionMode } from '../../../../shared/remote-runtime/pairing/mobile-pairing-connection-mode'
import type { MobileRelayMintFailure } from '../../../../shared/remote-runtime/relay/mobile-relay-mint-failure'

const { openAppHttpLink } = vi.hoisted(() => ({ openAppHttpLink: vi.fn(() => 'system') }))
vi.mock('@/lib/browser/navigation/app-http-link-open', () => ({ openAppHttpLink }))

vi.mock('./MobileHeroPairingStep', () => ({
  MobileHeroPairingStep: () => <div data-testid="pairing-step" />
}))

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

const unavailableIos = getInstallCopy('ios', fallbackTranslate)
const unavailableAndroid = getInstallCopy('android', fallbackTranslate)
const availableAndroid = getInstallCopy('android', fallbackTranslate, [verifiedAndroid])

const FORBIDDEN_TARGETS = /6766130217|apps\.apple\.com|\/v1\/ide\/downloads|data:image/i

type HeroFlowProps = React.ComponentProps<typeof HeroFlow>

function heroProps(overrides: Partial<HeroFlowProps> = {}): HeroFlowProps {
  return {
    stepIdx: 0 as StepIndex,
    platform: 'ios' as Platform,
    onPlatformChange: vi.fn(),
    installQrUrl: null,
    installCopy: unavailableIos,
    onOpenInstallUrl: vi.fn(),
    onCopyInstallUrl: vi.fn(),
    pairQrDataUrl: null,
    pairingUrl: null,
    pairingQrError: false,
    relayMintFailure: null as MobileRelayMintFailure | null,
    onUseLan: vi.fn(),
    onRetryRelay: vi.fn(),
    onCopyRelayDiagnostics: vi.fn(),
    pairLoading: false,
    connectionMode: 'local-only' as MobilePairingConnectionMode,
    onConnectionModeChange: vi.fn(),
    onRegeneratePairing: vi.fn(),
    canGeneratePairing: false,
    onCopyPairingCode: vi.fn(),
    networkInterfaces: [],
    customAddresses: [],
    selectedAddress: undefined,
    selectedAddressIsCustom: false,
    onSelectedAddressChange: vi.fn(),
    onCustomAddressSelect: vi.fn(),
    onCustomAddressRemove: vi.fn(),
    beforeCustomAddressChange: vi.fn(async () => true),
    onRefreshNetworkInterfaces: vi.fn(),
    refreshingNetworkInterfaces: false,
    onBack: vi.fn(),
    onContinue: vi.fn(),
    ...overrides
  }
}

describe('Mobile page download step', () => {
  it('shows the short unavailable state for iOS without any store link, download code, or QR', () => {
    const props = heroProps()
    const { container, getByRole, queryByAltText, queryByText, queryByRole } = render(
      <HeroFlow {...props} />
    )

    expect(queryByText('No official ROAN IDE Mobile app yet.')).not.toBeNull()
    expect(
      queryByText('Don’t scan with other apps. Already have a compatible client? Continue to pair.')
    ).not.toBeNull()
    expect(queryByText('Download the app.')).toBeNull()
    // The flow already shows the brief copy, so the notice only adds expandable help.
    expect(queryByText('No official ROAN IDE Mobile app for iOS yet')).toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable="ios"]')).not.toBeNull()
    expect(container.querySelector('details summary')?.textContent).toBe('Other ways to use ROAN')
    expect(queryByText('Copy install link')).toBeNull()
    expect(queryByText('Open App Store')).toBeNull()
    expect(queryByText('Download APK')).toBeNull()
    expect(queryByAltText('Install QR')).toBeNull()
    expect(queryByRole('button', { name: 'Install guide' })).toBeNull()
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS)

    fireEvent.click(getByRole('button', { name: 'Android' }))
    expect(props.onPlatformChange).toHaveBeenCalledWith('android')
    expect(props.onOpenInstallUrl).not.toHaveBeenCalled()
    expect(props.onCopyInstallUrl).not.toHaveBeenCalled()
  })

  it('shows the unavailable state for Android, keeps the install help entry, and keeps Continue available', () => {
    const props = heroProps({ platform: 'android', installCopy: unavailableAndroid })
    const { container, getByRole } = render(<HeroFlow {...props} />)

    expect(container.querySelector('[data-mobile-install-unavailable="android"]')).not.toBeNull()
    expect(container.textContent).toContain('No official ROAN IDE Mobile app yet.')
    expect(container.querySelector('img[alt="Install QR"]')).toBeNull()

    const helpButton = getByRole('button', { name: 'Install guide' })
    fireEvent.click(helpButton)
    expect(container.querySelector('[data-mobile-android-install-help="local"]')).not.toBeNull()
    expect(container.textContent).toContain('Android app not available yet')
    expect(openAppHttpLink).not.toHaveBeenCalled()
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS)

    fireEvent.click(getByRole('button', { name: /Continue/ }))
    expect(props.onContinue).toHaveBeenCalledTimes(1)
  })

  it('renders the verified CTA, copy action, install QR, and Android help once a release is trusted', () => {
    const props = heroProps({
      platform: 'android',
      installCopy: availableAndroid,
      installQrUrl: 'data:image/png;base64,install-qr'
    })
    const { container, getByRole, queryByText } = render(<HeroFlow {...props} />)

    expect(queryByText('Download the app.')).not.toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable]')).toBeNull()
    expect(container.querySelector('img[alt="Install QR"]')?.getAttribute('src')).toBe(
      'data:image/png;base64,install-qr'
    )

    fireEvent.click(getByRole('button', { name: 'Download APK' }))
    expect(props.onOpenInstallUrl).toHaveBeenCalledTimes(1)
    fireEvent.click(getByRole('button', { name: 'Copy install link' }))
    expect(props.onCopyInstallUrl).toHaveBeenCalledTimes(1)

    fireEvent.click(getByRole('button', { name: 'Install guide' }))
    expect(openAppHttpLink).toHaveBeenCalledWith(verifiedAndroid.url, expect.anything())
  })

  it('recovers when the trusted source publishes a release and hides again when it is withdrawn', () => {
    const props = heroProps({ platform: 'android', installCopy: unavailableAndroid })
    const { container, rerender, queryByText } = render(<HeroFlow {...props} />)
    expect(container.querySelector('[data-mobile-install-unavailable="android"]')).not.toBeNull()

    rerender(<HeroFlow {...props} installCopy={availableAndroid} />)
    expect(queryByText('Download the app.')).not.toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable]')).toBeNull()
    expect(queryByText('Download APK')).not.toBeNull()

    rerender(<HeroFlow {...props} installCopy={unavailableAndroid} />)
    expect(container.querySelector('[data-mobile-install-unavailable="android"]')).not.toBeNull()
    expect(queryByText('Download APK')).toBeNull()
    expect(queryByText('No official ROAN IDE Mobile app yet.')).not.toBeNull()
  })

  it('keeps step 2 reachable and pairing completion unchanged', () => {
    const onDone = vi.fn()
    const props = heroProps({ stepIdx: 1, onDone })
    const { getByTestId, getByRole } = render(<HeroFlow {...props} />)

    expect(getByTestId('pairing-step')).not.toBeNull()
    fireEvent.click(getByRole('button', { name: /Done/ }))
    expect(onDone).toHaveBeenCalledTimes(1)
  })
})
