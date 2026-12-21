import { useState } from 'react'
import { isMacUserAgent } from '@/app-shell/platform/user-agent-platform'
import { getRoanDownloadPageUrl, ROAN_DMG_GUIDE } from '../../../../../shared/updater/roan-update'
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
        <p className="break-words text-xs leading-relaxed text-muted-foreground">{ROAN_DMG_GUIDE}</p>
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
          ? '正在核对…'
          : phase === 'failed'
            ? '重试下载'
            : mac
              ? '下载官方 DMG'
              : '手动下载'}
      </Button>
      {phase === 'failed' && (
        <p role="alert" className="break-words text-xs text-destructive">
          暂未打开新版安装包，请重新检查更新或重试。
        </p>
      )}
      {phase === 'opened' && (
        <p role="status" className="break-words text-xs text-muted-foreground">
          {mac && !manualMac ? ROAN_DMG_GUIDE : '已交给浏览器，仍需手动安装。'}
        </p>
      )}
    </div>
  )
}
