import type { Platform } from './MobileHero'
import { useTranslate } from '@/i18n/use-translate'

type MobileInstallUnavailableNoticeProps = {
  platforms: readonly Platform[]
  className?: string
  /** When false, the caller already shows the brief title/body and only the expandable help is rendered. */
  showBrief?: boolean
}

/**
 * Brief notice for platforms without a verified ROAN IDE Mobile release, plus expandable local help.
 * It never renders a store link, download link, download QR code, or download code.
 */
export function MobileInstallUnavailableNotice({
  platforms,
  className,
  showBrief = true
}: MobileInstallUnavailableNoticeProps): React.JSX.Element | null {
  const t = useTranslate()
  if (platforms.length === 0) {
    return null
  }
  const both = platforms.includes('ios') && platforms.includes('android')
  const platformName = both
    ? t('auto.components.mobile.mobile.installUnavailable.platformBoth', 'iOS or Android')
    : platforms[0] === 'ios'
      ? t('auto.components.mobile.MobileHero.711e6f4b47', 'iOS')
      : t('auto.components.mobile.MobileHero.ac1eb64952', 'Android')
  const title = both
    ? t(
        'auto.components.mobile.mobile.installUnavailable.allPlatformsTitle',
        'No official ROAN IDE Mobile app for iOS or Android yet'
      )
    : t(
        'auto.components.mobile.mobile.installUnavailable.singlePlatformTitle',
        'No official ROAN IDE Mobile app for {{platform}} yet',
        { platform: platformName }
      )

  return (
    <div
      role="note"
      data-mobile-install-unavailable={platforms.join(',')}
      className={className ?? 'space-y-2 text-xs leading-relaxed text-muted-foreground'}
    >
      {showBrief ? (
        <>
          <p className="font-medium text-foreground">{title}</p>
          <p>
            {t(
              'auto.components.mobile.mobile.installUnavailable.body',
              'Don’t scan with other apps. Already have a compatible client? Continue to pair.'
            )}
          </p>
        </>
      ) : null}
      <details className="space-y-1" data-mobile-install-help="details">
        <summary className="cursor-pointer font-medium text-foreground">
          {t(
            'auto.components.mobile.mobile.installUnavailable.alternativesTitle',
            'Other ways to use ROAN'
          )}
        </summary>
        <ul className="list-disc space-y-1 pl-4 pt-1">
          <li>
            {t(
              'auto.components.mobile.mobile.installUnavailable.alternativeDesktop',
              'On your computer, keep using the ROAN IDE desktop app (macOS and Windows).'
            )}
          </li>
          <li>
            {t(
              'auto.components.mobile.mobile.installUnavailable.alternativeWorkbench',
              'On your phone, open the ROAN OS workbench in a browser — web task dispatch and status only, not remote control.'
            )}
          </li>
          <li>
            {t(
              'auto.components.mobile.mobile.installUnavailable.alternativeWebClient',
              'To use the official ROAN IDE web client, go to Settings → Remote ROAN IDE servers, choose Share (or Manage if links already exist) on This computer, select Another device, choose Create link, and open Browser link in a browser. Some builds have no Browser link (the dialog says “Browser link unavailable in this build”); the Access link and mobile pairing codes can’t replace it. Create links only for trusted devices you use yourself, and don’t share the access link.'
            )}
          </li>
          <li>
            {t(
              'auto.components.mobile.mobile.installUnavailable.alternativeExistingClient',
              'If ROAN IDE Mobile or another compatible client is already installed, continue to the pairing step or use the pairing section below. Pairing, paired-device management, and revocation keep working.'
            )}
          </li>
        </ul>
      </details>
    </div>
  )
}
