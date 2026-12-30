import type { Platform } from './MobileHero'
import { translate } from '@/i18n/i18n'
import type { Translate } from '@/i18n/use-translate'
import {
  resolveRoanMobileAppAvailability,
  ROAN_VERIFIED_MOBILE_RELEASES,
  type VerifiedRoanMobileRelease
} from '../../../../shared/mobile-app/roan-mobile-app-distribution'

/** Install copy resolved from the trusted mobile release source; a null URL never becomes a button, link, or QR code. */
export type InstallCopy =
  | { available: true; platform: Platform; ctaLabel: string; sourceLabel: string; url: string }
  | { available: false; platform: Platform; ctaLabel: null; sourceLabel: null; url: null }

export function getInstallCopy(
  platform: Platform,
  t: Translate = translate,
  releases: readonly VerifiedRoanMobileRelease[] = ROAN_VERIFIED_MOBILE_RELEASES
): InstallCopy {
  const availability = resolveRoanMobileAppAvailability(platform, releases)
  if (!availability.available) {
    return { available: false, platform, ctaLabel: null, sourceLabel: null, url: null }
  }
  const ctaLabel =
    availability.kind === 'app-store'
      ? t('auto.components.mobile.mobile.platform.copy.openAppStore', 'Open App Store')
      : availability.kind === 'play-store'
        ? t('auto.components.mobile.mobile.platform.copy.openPlayStore', 'Open Google Play')
        : t('auto.components.mobile.mobile.platform.copy.downloadApk', 'Download APK')
  const sourceLabel =
    availability.kind === 'app-store'
      ? t('auto.components.settings.MobileSettingsPane.b5a2ed83ff', 'App Store')
      : availability.kind === 'play-store'
        ? t('auto.components.settings.MobileSettingsPane.googlePlayLabel', 'Google Play')
        : t('auto.components.settings.MobileSettingsPane.androidApkLabel', 'Android APK')
  return { available: true, platform, ctaLabel, sourceLabel, url: availability.url }
}
