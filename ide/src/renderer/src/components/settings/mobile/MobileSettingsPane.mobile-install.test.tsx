// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MobileSettingsPane } from './MobileSettingsPane'
import type { VerifiedRoanMobileRelease } from '../../../../../shared/mobile-app/roan-mobile-app-distribution'

const { openAppHttpLink } = vi.hoisted(() => ({ openAppHttpLink: vi.fn(() => 'system') }))

vi.mock('@/lib/browser/navigation/app-http-link-open', () => ({ openAppHttpLink }))
vi.mock('@/store/use-app-store-keys', () => ({
  useAppStoreKey: (
    _key: string,
    selector: (value: { showMobileButton: boolean }) => unknown
  ) => selector({ showMobileButton: true })
}))
vi.mock('@/store/actions', () => ({
  appStoreActions: { updateSettings: vi.fn(async () => {}) }
}))
vi.mock('../section-layout/SearchableSetting', () => ({
  SearchableSetting: ({ children }: { children: React.ReactNode }) => <div>{children}</div>
}))
vi.mock('../section-layout/SettingsGroup', () => ({
  SettingsGroup: ({ children }: { children: React.ReactNode }) => <div>{children}</div>
}))
vi.mock('../form-controls/SettingsFormControls', () => ({
  SettingsSwitchRow: ({ label }: { label: string }) => <div>{label}</div>
}))
vi.mock('../host-scope/SettingsHostScopePicker', () => ({
  SettingsHostScopeUnavailableNotice: () => null
}))
vi.mock('./MobilePane', () => ({
  MobilePane: () => <div data-testid="mobile-pane">pairing and paired devices</div>
}))
vi.mock('./pairing/RemoteMobilePairingPane', () => ({
  RemoteMobilePairingPane: () => <div data-testid="remote-mobile-pane" />
}))
vi.mock('./mobile-settings-search', () => ({
  getMobileOverviewSearchEntry: () => ({ title: 'Mobile', description: '', keywords: [] }),
  getMobileSidebarShortcutSearchEntry: () => ({ title: '', description: '', keywords: [] })
}))

afterEach(() => {
  cleanup()
  openAppHttpLink.mockClear()
})

const verifiedIos: VerifiedRoanMobileRelease = {
  platform: 'ios',
  kind: 'app-store',
  url: 'https://apps.apple.com/app/roan-ide-mobile/id6500000001',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const verifiedAndroidApk: VerifiedRoanMobileRelease = {
  platform: 'android',
  kind: 'direct-apk',
  url: 'https://ide.roan.example.com/downloads/roan-ide-mobile-0.2.0.apk',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const FORBIDDEN_INSTALL_TARGETS = /6766130217|apps\.apple\.com|\/v1\/ide\/downloads/

describe('Settings > Mobile install section', () => {
  it('shows the unavailable notice for both platforms without store or desktop-download links and keeps pairing available', () => {
    const { container, getByTestId, queryByText } = render(<MobileSettingsPane />)

    expect(container.querySelector('[data-mobile-install-unavailable="ios,android"]')).not.toBeNull()
    expect(container.textContent).toContain('No official ROAN IDE Mobile app for iOS or Android yet')
    expect(container.textContent).toContain(
      'Don’t scan with other apps. Already have a compatible client? Continue to pair.'
    )
    expect(container.querySelector('details summary')?.textContent).toBe('Other ways to use ROAN')
    expect(container.textContent).toContain('ROAN OS workbench')
    expect(container.textContent).toContain('Remote ROAN IDE servers')
    expect(container.textContent).toContain('Another device')
    expect(container.textContent).toContain('Create link')
    expect(container.textContent).toContain('Browser link')
    expect(container.textContent).toContain('mobile pairing codes can’t replace it')
    expect(container.textContent).not.toContain('Share this ROAN IDE server')
    expect(container.textContent).not.toContain('New Link')
    expect(queryByText('App Store')).toBeNull()
    expect(queryByText('Android APK')).toBeNull()
    expect(queryByText(/Install ROAN IDE Mobile from the/)).toBeNull()
    expect(container.querySelectorAll('a, img')).toHaveLength(0)
    expect(container.innerHTML).not.toMatch(FORBIDDEN_INSTALL_TARGETS)
    // Existing pairing, paired-device management, and the sidebar switch stay mounted.
    expect(getByTestId('mobile-pane')).not.toBeNull()
    expect(queryByText('Show ROAN IDE Mobile button')).not.toBeNull()
  })

  it('recovers the original install links once the trusted source lists verified releases', () => {
    const { container, getByRole, queryByText } = render(
      <MobileSettingsPane installReleases={[verifiedIos, verifiedAndroidApk]} />
    )

    expect(container.querySelector('[data-mobile-install-unavailable]')).toBeNull()
    expect(queryByText(/Install ROAN IDE Mobile from the/)).not.toBeNull()
    fireEvent.click(getByRole('button', { name: 'App Store' }))
    expect(openAppHttpLink).toHaveBeenCalledWith(verifiedIos.url, expect.anything())
    fireEvent.click(getByRole('button', { name: 'Android APK' }))
    expect(openAppHttpLink).toHaveBeenCalledWith(verifiedAndroidApk.url, expect.anything())
    expect(container.innerHTML).not.toMatch(FORBIDDEN_INSTALL_TARGETS)
  })

  it('mixes an available platform with an unavailable one per platform', () => {
    const { container, getByRole, queryByText } = render(
      <MobileSettingsPane installReleases={[verifiedAndroidApk]} />
    )

    expect(container.querySelector('[data-mobile-install-unavailable="ios"]')).not.toBeNull()
    expect(queryByText('No official ROAN IDE Mobile app for iOS yet')).not.toBeNull()
    expect(queryByText('App Store')).toBeNull()
    fireEvent.click(getByRole('button', { name: 'Android APK' }))
    expect(openAppHttpLink).toHaveBeenCalledWith(verifiedAndroidApk.url, expect.anything())
  })

  it('keeps the remote pairing pane for environment-scoped settings', () => {
    const { getByTestId, container } = render(
      <MobileSettingsPane
        hostScope={{
          target: { kind: 'environment', environmentId: 'env-synthetic' },
          available: true
        }}
      />
    )
    expect(getByTestId('remote-mobile-pane')).not.toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable="ios,android"]')).not.toBeNull()
  })
})
