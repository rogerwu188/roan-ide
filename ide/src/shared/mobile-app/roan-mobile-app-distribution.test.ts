import { describe, expect, it } from 'vitest'
import {
  isTrustedRoanMobileRelease,
  resolveRoanMobileAppAvailability,
  ROAN_MOBILE_DISTRIBUTION_SOURCE_ID,
  ROAN_VERIFIED_MOBILE_RELEASES,
  type VerifiedRoanMobileRelease
} from './roan-mobile-app-distribution'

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

const verifiedAndroidPlay: VerifiedRoanMobileRelease = {
  platform: 'android',
  kind: 'play-store',
  url: 'https://play.google.com/store/apps/details?id=life.roan.ide.mobile',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

describe('ROAN mobile app distribution availability', () => {
  it('offers neither platform from the shipped trusted source', () => {
    expect(ROAN_VERIFIED_MOBILE_RELEASES).toEqual([])
    expect(resolveRoanMobileAppAvailability('ios')).toEqual({
      available: false,
      platform: 'ios',
      reason: 'no-verified-release',
      sourceId: ROAN_MOBILE_DISTRIBUTION_SOURCE_ID
    })
    expect(resolveRoanMobileAppAvailability('android')).toEqual({
      available: false,
      platform: 'android',
      reason: 'no-verified-release',
      sourceId: ROAN_MOBILE_DISTRIBUTION_SOURCE_ID
    })
  })

  it('rejects the third-party App Store listing and the desktop-only downloads endpoint', () => {
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedIos,
        url: 'https://apps.apple.com/app/roan-ide/id6766130217'
      })
    ).toBe(false)
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedIos,
        url: 'https://apps.apple.com/us/app/roan-ide/id6766130217'
      })
    ).toBe(false)
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedAndroidApk,
        url: 'https://agents.roan.example.com/v1/ide/downloads'
      })
    ).toBe(false)
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedAndroidPlay,
        url: 'https://agents.roan.example.com/v1/ide/downloads/'
      })
    ).toBe(false)
  })

  it('rejects records that are not verifiably ROAN HTTPS downloads for the platform', () => {
    expect(isTrustedRoanMobileRelease({ ...verifiedIos, url: 'http://apps.apple.com/app/x/id6500000001' })).toBe(false)
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedAndroidApk,
        url: 'https://user:pass@ide.roan.example.com/downloads/roan-ide-mobile.apk'
      })
    ).toBe(false)
    expect(isTrustedRoanMobileRelease({ ...verifiedAndroidApk, url: 'https://example.com/roan-ide-mobile.apk' })).toBe(false)
    expect(isTrustedRoanMobileRelease({ ...verifiedIos, kind: 'direct-apk' })).toBe(false)
    expect(isTrustedRoanMobileRelease({ ...verifiedAndroidApk, kind: 'app-store' })).toBe(false)
    expect(isTrustedRoanMobileRelease({ ...verifiedIos, verifiedAt: '  ' })).toBe(false)
    expect(
      isTrustedRoanMobileRelease({ ...verifiedIos, publisher: 'third-party' as 'ROAN' })
    ).toBe(false)
    expect(
      isTrustedRoanMobileRelease({
        ...verifiedAndroidPlay,
        url: 'https://play.google.com/store/apps/details'
      })
    ).toBe(false)
  })

  it('accepts verified ROAN releases and recovers each platform independently', () => {
    expect(isTrustedRoanMobileRelease(verifiedIos)).toBe(true)
    expect(isTrustedRoanMobileRelease(verifiedAndroidApk)).toBe(true)
    expect(isTrustedRoanMobileRelease(verifiedAndroidPlay)).toBe(true)

    expect(resolveRoanMobileAppAvailability('ios', [verifiedIos])).toEqual({
      available: true,
      platform: 'ios',
      kind: 'app-store',
      url: verifiedIos.url,
      sourceId: ROAN_MOBILE_DISTRIBUTION_SOURCE_ID
    })
    expect(resolveRoanMobileAppAvailability('android', [verifiedAndroidApk])).toMatchObject({
      available: true,
      platform: 'android',
      kind: 'direct-apk',
      url: verifiedAndroidApk.url
    })
    expect(resolveRoanMobileAppAvailability('android', [verifiedAndroidPlay])).toMatchObject({
      available: true,
      kind: 'play-store'
    })
    // An iOS release never enables Android, and vice versa.
    expect(resolveRoanMobileAppAvailability('android', [verifiedIos]).available).toBe(false)
    expect(resolveRoanMobileAppAvailability('ios', [verifiedAndroidApk]).available).toBe(false)
  })

  it('skips rejected records and uses the first valid release', () => {
    const rejectedThirdParty: VerifiedRoanMobileRelease = {
      ...verifiedIos,
      url: 'https://apps.apple.com/app/roan-ide/id6766130217'
    }
    const secondVerified: VerifiedRoanMobileRelease = {
      ...verifiedIos,
      url: 'https://apps.apple.com/app/roan-ide-mobile/id6500000002'
    }
    expect(
      resolveRoanMobileAppAvailability('ios', [rejectedThirdParty, verifiedIos, secondVerified])
    ).toMatchObject({ available: true, url: verifiedIos.url })
  })
})
