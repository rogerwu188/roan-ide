import { describe, expect, it } from 'vitest'
import { getInstallCopy } from './mobile-platform-copy'
import type { Translate } from '@/i18n/use-translate'
import type { VerifiedRoanMobileRelease } from '../../../../shared/mobile-app/roan-mobile-app-distribution'

const fallbackTranslate: Translate = (_key, fallback) => fallback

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

const FORBIDDEN_INSTALL_TARGETS = /6766130217|apps\.apple\.com|\/v1\/ide\/downloads/

describe('mobile install copy', () => {
  it('returns no URL or label for iOS or Android from the shipped trusted source', () => {
    for (const platform of ['ios', 'android'] as const) {
      const copy = getInstallCopy(platform, fallbackTranslate)
      expect(copy).toEqual({
        available: false,
        platform,
        ctaLabel: null,
        sourceLabel: null,
        url: null
      })
      expect(JSON.stringify(copy)).not.toMatch(FORBIDDEN_INSTALL_TARGETS)
    }
  })

  it('never turns the third-party listing or the desktop downloads page into install copy', () => {
    const rejected: VerifiedRoanMobileRelease[] = [
      { ...verifiedIos, url: 'https://apps.apple.com/app/roan-ide/id6766130217' },
      { ...verifiedAndroidApk, url: 'https://agents.roan.example.com/v1/ide/downloads' },
      { ...verifiedAndroidPlay, url: 'https://agents.roan.example.com/v1/ide/downloads' }
    ]
    for (const platform of ['ios', 'android'] as const) {
      const copy = getInstallCopy(platform, fallbackTranslate, rejected)
      expect(copy.available).toBe(false)
      expect(copy.url).toBeNull()
      expect(JSON.stringify(copy)).not.toMatch(FORBIDDEN_INSTALL_TARGETS)
    }
  })

  it('recovers labels and the verified URL once the trusted source lists a release', () => {
    expect(getInstallCopy('ios', fallbackTranslate, [verifiedIos])).toEqual({
      available: true,
      platform: 'ios',
      ctaLabel: 'Open App Store',
      sourceLabel: 'App Store',
      url: verifiedIos.url
    })
    expect(getInstallCopy('android', fallbackTranslate, [verifiedAndroidApk])).toEqual({
      available: true,
      platform: 'android',
      ctaLabel: 'Download APK',
      sourceLabel: 'Android APK',
      url: verifiedAndroidApk.url
    })
    expect(getInstallCopy('android', fallbackTranslate, [verifiedAndroidPlay])).toEqual({
      available: true,
      platform: 'android',
      ctaLabel: 'Open Google Play',
      sourceLabel: 'Google Play',
      url: verifiedAndroidPlay.url
    })
    // Listing iOS alone leaves Android unavailable.
    expect(getInstallCopy('android', fallbackTranslate, [verifiedIos]).available).toBe(false)
  })
})
