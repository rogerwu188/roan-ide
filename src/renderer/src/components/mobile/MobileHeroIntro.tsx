import { ArrowRight } from 'lucide-react'
import { AndroidLogo, IosBrandIcon } from './MobileBrandIcons'
import { MobileInstallUnavailableNotice } from './MobileInstallUnavailableNotice'
import { getInstallCopy } from './mobile-platform-copy'
import type { Platform } from './MobileHero'
import {
  ROAN_VERIFIED_MOBILE_RELEASES,
  type VerifiedRoanMobileRelease
} from '../../../../shared/mobile-app/roan-mobile-app-distribution'
import { useTranslate } from '@/i18n/use-translate'

export function HeroIntro({
  onStart,
  installReleases = ROAN_VERIFIED_MOBILE_RELEASES
}: {
  onStart: () => void
  installReleases?: readonly VerifiedRoanMobileRelease[]
}): React.JSX.Element {
  const t = useTranslate()
  const iosInstall = getInstallCopy('ios', t, installReleases)
  const androidInstall = getInstallCopy('android', t, installReleases)
  const anyAvailable = iosInstall.available || androidInstall.available
  const unavailablePlatforms: Platform[] = []
  if (!iosInstall.available) {
    unavailablePlatforms.push('ios')
  }
  if (!androidInstall.available) {
    unavailablePlatforms.push('android')
  }
  return (
    <div className="mp-intro-shell">
      <div className="mp-eyebrow-row">
        <span className="mp-eyebrow">
          {t('auto.components.mobile.MobileHero.5410d55d79', 'ROAN IDE Mobile')}
        </span>
      </div>
      <h1 className="mp-h1">
        {t('auto.components.mobile.MobileHero.cd4e5e816f', 'Your workspaces, in your pocket.')}
      </h1>
      <p className="mp-lead">
        {t(
          'auto.components.mobile.MobileHero.b4ccce5cb7',
          "Control ROAN IDE from your phone. Check on agents, review changes, and kick off tasks while you're away from your desk."
        )}
      </p>
      {anyAvailable ? (
        <div
          className="mp-platform-badges"
          aria-label={t('auto.components.mobile.MobileHero.ec0607bf66', 'Supported mobile platforms')}
        >
          <span className="mp-platform-label">
            {t('auto.components.mobile.MobileHero.da1d5e5ed0', 'Available on')}
          </span>
          {iosInstall.available ? (
            <span className="mp-platform-badge">
              <IosBrandIcon />
              {t('auto.components.mobile.MobileHero.711e6f4b47', 'iOS')}
            </span>
          ) : null}
          {androidInstall.available ? (
            <span className="mp-platform-badge">
              <AndroidLogo />
              {t('auto.components.mobile.MobileHero.ac1eb64952', 'Android')}
            </span>
          ) : null}
        </div>
      ) : null}
      {unavailablePlatforms.length > 0 ? (
        <MobileInstallUnavailableNotice
          platforms={unavailablePlatforms}
          className="mp-disclosure-hint space-y-2"
        />
      ) : null}
      <div className="mp-cta-row">
        <button
          type="button"
          className="mp-primary-action mp-flow-primary-action"
          onClick={onStart}
        >
          {t('auto.components.mobile.MobileHero.10d27b4cba', 'Get started')}
          <ArrowRight className="size-3.5" />
        </button>
      </div>
    </div>
  )
}
