// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HeroPaired } from './MobileHeroPairedDevices'
import { MobilePairedDevicesSection } from '../settings/mobile/pairing/MobilePairedDevicesSection'
import type { PairedMobileDevice } from './paired-mobile-devices'

afterEach(() => cleanup())

const pairedDevice: PairedMobileDevice = {
  deviceId: 'device-synthetic-1',
  name: 'Synthetic Phone',
  pairedAt: 1_765_000_000_000,
  lastSeenAt: 1_765_000_100_000,
  keyFingerprint: 'ABCD1234'
}

describe('already paired mobile devices', () => {
  it('keeps revocation and pairing another device available on the Mobile page', () => {
    const onPairAnother = vi.fn()
    const onRevoke = vi.fn()
    const { getByText, getByRole } = render(
      <HeroPaired
        devices={[pairedDevice]}
        onPairAnother={onPairAnother}
        onRevoke={onRevoke}
        revokingDeviceIds={[]}
      />
    )

    expect(getByText('Your phone is paired.')).not.toBeNull()
    expect(getByText('Synthetic Phone')).not.toBeNull()

    fireEvent.click(getByRole('button', { name: 'Revoke Synthetic Phone' }))
    expect(onRevoke).toHaveBeenCalledWith('device-synthetic-1')

    fireEvent.click(getByRole('button', { name: /Pair another device/ }))
    expect(onPairAnother).toHaveBeenCalledTimes(1)
  })

  it('disables revocation while a revoke is in flight', () => {
    const { getByRole } = render(
      <HeroPaired
        devices={[pairedDevice]}
        onPairAnother={vi.fn()}
        onRevoke={vi.fn()}
        revokingDeviceIds={['device-synthetic-1']}
      />
    )
    expect(getByRole('button', { name: 'Revoke Synthetic Phone' }).hasAttribute('disabled')).toBe(true)
  })

  it('keeps paired-device management and revocation in Settings > Mobile', () => {
    const onRevokeDevice = vi.fn()
    const { getByText, getByRole } = render(
      <MobilePairedDevicesSection
        devices={[pairedDevice]}
        hasQrCode={false}
        onRevokeDevice={onRevokeDevice}
      />
    )

    expect(getByText('Paired devices')).not.toBeNull()
    expect(getByText('Synthetic Phone')).not.toBeNull()
    fireEvent.click(getByRole('button', { name: 'Revoke Synthetic Phone' }))
    expect(onRevokeDevice).toHaveBeenCalledWith('device-synthetic-1')
  })

  it('keeps the empty paired-device state', () => {
    const { getByText } = render(
      <MobilePairedDevicesSection devices={[]} hasQrCode={false} onRevokeDevice={vi.fn()} />
    )
    expect(getByText('No devices paired yet.')).not.toBeNull()
  })
})
