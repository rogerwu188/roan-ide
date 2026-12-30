import { useState } from 'react'
import { ExternalLink } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'
import { useTranslate } from '@/i18n/use-translate'
import type { InstallCopy } from './mobile-platform-copy'

type MobileAndroidInstallHelpProps = {
  installCopy: InstallCopy
}

const LOCAL_HELP_ID = 'mobile-android-install-help'

/**
 * Android install guide entry. With a verified release it opens the trusted install URL;
 * while Android is unavailable it toggles a local help note with no links, install QR, or download code.
 */
export function MobileAndroidInstallHelp({
  installCopy
}: MobileAndroidInstallHelpProps): React.JSX.Element {
  const t = useTranslate()
  const [helpOpen, setHelpOpen] = useState(false)
  const guideUrl = installCopy.available ? installCopy.url : null

  return (
    <div className="mt-2 space-y-1">
      <Button
        type="button"
        variant="link"
        size="xs"
        className="h-6 px-0 text-xs text-muted-foreground hover:text-foreground"
        aria-expanded={guideUrl === null ? helpOpen : undefined}
        aria-controls={guideUrl === null ? LOCAL_HELP_ID : undefined}
        onClick={(event) => {
          if (guideUrl !== null) {
            openAppHttpLink(guideUrl, { event })
            return
          }
          setHelpOpen((open) => !open)
        }}
      >
        {t('auto.components.mobile.MobileHero.androidHelp.guide', 'Install guide')}
        <ExternalLink className="size-3" />
      </Button>
      {guideUrl === null && helpOpen ? (
        <div
          id={LOCAL_HELP_ID}
          role="note"
          data-mobile-android-install-help="local"
          className="space-y-1 text-xs leading-relaxed text-muted-foreground"
        >
          <p className="font-medium text-foreground">
            {t(
              'auto.components.mobile.MobileHero.androidHelp.unavailableTitle',
              'Android app not available yet'
            )}
          </p>
          <p>
            {t(
              'auto.components.mobile.MobileHero.androidHelp.unavailableBody',
              'There’s no official ROAN IDE Mobile APK to download. Don’t install apps with similar names from other sources. If you already have a compatible client, continue to pair.'
            )}
          </p>
        </div>
      ) : null}
    </div>
  )
}
