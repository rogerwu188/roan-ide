import { useTranslate } from '@/i18n/use-translate'
import { useState } from 'react'
import { isMacUserAgent } from '@/app-shell/platform/user-agent-platform'
import { getRoanDownloadPageUrl, roanDmgGuide } from '../../../../../shared/updater/roan-update'
import { Button } from '../../ui/button'

export function OfficialInstallerButton({
  version,
  manualMac = false,
  testId
}: {
  version?: string
  manualMac?: boolean
  testId?: string
}): React.JSX.Element {
  const t = useTranslate()

  const mac = manualMac || isMacUserAgent()
  const [phase, setPhase] = useState<'idle' | 'opening' | 'failed' | 'opened'>('idle')
  const open = async (): Promise<void> => {
    if (phase === 'opening') {
      return
    }
    setPhase('opening')
    try {
      const openInstaller = window.api.updater.openOfficialInstaller
      if (!openInstaller) {
        await window.api.shell.openUrl(getRoanDownloadPageUrl())
        setPhase('idle')
        return
      }
      setPhase((await openInstaller(version)) ? 'opened' : 'failed')
    } catch {
      setPhase('failed')
    }
  }
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      {manualMac && (
        <p className="break-words text-xs leading-relaxed text-muted-foreground">
          {roanDmgGuide(t)}
        </p>
      )}
      <Button
        type="button"
        variant={manualMac ? 'default' : 'outline'}
        size="sm"
        data-testid={testId}
        disabled={phase === 'opening'}
        onClick={() => void open()}
      >
        {phase === 'opening'
          ? t('roan.verifying', 'Verifying…')
          : phase === 'failed'
            ? t('roan.retryDownload', 'Retry download')
            : mac
              ? t('roan.downloadOfficialDMG', 'Download official DMG')
              : t('roan.downloadManually', 'Download manually')}
      </Button>
      {phase === 'failed' && (
        <p role="alert" className="break-words text-xs text-destructive">
          {t(
            'roan.couldntOpenTheNewInstallerCheckForUpdates',
            'Couldn’t open the new installer. Check for updates or try again.'
          )}
        </p>
      )}
      {phase === 'opened' && (
        <p role="status" className="break-words text-xs text-muted-foreground">
          {mac && !manualMac
            ? roanDmgGuide(t)
            : t(
                'roan.openedInYourBrowserInstallManually',
                'Opened in your browser. Install manually.'
              )}
        </p>
      )}
    </div>
  )
}
