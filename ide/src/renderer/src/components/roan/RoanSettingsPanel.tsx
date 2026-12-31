import { useTranslate, type Translate } from '@/i18n/use-translate'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import React, { useCallback, useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { RoanAccountChoices } from './RoanAccountChoices'
import { roanIdentityLabel } from './roan-auth-state'
import { Switch } from '@/components/ui/switch'
import type { RoanAuthStatus, RoanSettings } from '../../../../shared/roan/types'
import type { UpdateStatus } from '../../../../shared/updater/update-status-types'
import { roanStagingText, roanUpdateFailureHint } from '../../../../shared/updater/roan-update'
import { OfficialInstallerButton } from '../maintenance/update-card/OfficialInstallerButton'
import { runUpdateCheck } from '@/components/settings/updates/run-update-check'
import { MarketplaceAccess } from '../plugins/list/MarketplaceAccess'
import { openPluginsSettings } from '../settings/navigation/open-plugins-settings'
import { roanUi } from './roan-ui-state'
import { RoanVoiceSettings } from './RoanVoiceSettings'

/** ROAN「关于」里的更新状态灰字：只有确实有新版本才提示下载；无更新/失败都只显示灰字。 */
function roanUpdateStatusText(status: UpdateStatus, t: Translate): string {
  switch (status.state) {
    case 'idle':
      return ''
    case 'checking':
      return t('roan.checkingForUpdates', 'Checking for updates…')
    case 'not-available':
      return status.checkFailed
        ? t('roan.cantCheckForUpdates', 'Can’t check for updates')
        : t('roan.upToDate', 'Up to date')
    case 'available':
      return t('roan.versionAvailable', 'Version {{value0}} available', {
        value0: status.version
      })
    case 'downloading':
      return status.percent >= 100
        ? roanStagingText(t)
        : t('roan.downloading', 'Downloading {{value0}} ({{value1}}%)', {
            value0: status.version,
            value1: uiNumberFormat().format(status.percent)
          })
    case 'downloaded':
      return status.installing
        ? t('roan.preparingToRestartAndInstall', 'Preparing to restart and install…')
        : t('roan.downloadedRestartToInstall', '{{value0}} downloaded. Restart to install.', {
            value0: status.version
          })
    case 'error':
      return roanUpdateFailureHint(status.message, t)
  }
}

/** ROAN 设置：账号（钥匙串里的个人密钥）、调度中心地址、隐藏项开关（默认全关）。 */
export function RoanSettingsPanel({
  auth,
  onAuth
}: {
  auth: RoanAuthStatus | null
  onAuth: (status: RoanAuthStatus) => void
}): React.JSX.Element {
  const t = useTranslate()

  const [settings, setSettings] = useState<RoanSettings | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    void window.api.roan.getSettings().then((s) => {
      if (alive) {
        setSettings(s)
      }
    })
    return () => {
      alive = false
    }
  }, [])

  const patch = useCallback(
    async (p: Partial<RoanSettings>) => {
      setError(null)
      try {
        const next = await window.api.roan.updateSettings(p)
        setSettings(next)
        setMessage(t('roan.saved', 'Saved'))
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err))
      }
    },
    [t]
  )

  const logout = useCallback(async () => {
    await window.api.roan.logout()
    const status = await window.api.roan.getAuthStatus()
    onAuth(status)
  }, [onAuth])

  const [appVersion, setAppVersion] = useState<string | null>(null)
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus>({ state: 'idle' })

  useEffect(() => {
    let alive = true
    void window.api.updater.getVersion().then((v) => {
      if (alive) {
        setAppVersion(v)
      }
    })
    void window.api.updater.getStatus().then((s) => {
      if (alive) {
        setUpdateStatus(s)
      }
    })
    const off = window.api.updater.onStatus((s) => setUpdateStatus(s))
    return () => {
      alive = false
      off()
    }
  }, [])

  const manualMac = updateStatus.state === 'available' && updateStatus.manualMacUpdate
  const targetVersion = 'version' in updateStatus ? updateStatus.version : undefined

  return (
    <div className="mx-auto flex min-h-0 w-full max-w-2xl flex-1 flex-col gap-5 overflow-auto py-1">
      <section className="space-y-2 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">{t('roan.signIn', 'Sign in')}</h3>
        {auth?.configured ? (
          <>
            <div className="break-words text-xs text-muted-foreground">
              {roanIdentityLabel(auth, t)}
            </div>
            {auth.errorMsg ? (
              <div className="text-xs text-destructive">
                {t('roan.signInCheckFailed', 'Sign-in check failed · ')}
                {auth.errorMsg}
              </div>
            ) : null}
            <RoanAccountChoices inline />
            <div className="flex gap-2 pt-1">
              <Button type="button" size="xs" variant="outline" onClick={() => roanUi.openLogin()}>
                {t('roan.addSiteAccount', 'Add another account')}
              </Button>
              <Button type="button" size="xs" variant="ghost" onClick={() => void logout()}>
                {t('roan.signOut', 'Sign out')}
              </Button>
            </div>
          </>
        ) : (
          <div className="space-y-2">
            <div className="text-xs text-muted-foreground">
              {t('roan.notSignedInToROANOS', 'Not signed in to ROAN OS.')}
            </div>
            <Button type="button" size="xs" onClick={() => roanUi.openLogin()}>
              {t('roan.signIn', 'Sign in')}
            </Button>
          </div>
        )}
      </section>

      <RoanVoiceSettings />

      <section className="space-y-3 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">
          {t('roan.advancedSettings', 'Advanced settings')}
        </h3>
        <MarketplaceAccess
          onBrowse={() => {
            roanUi.closePanel()
            openPluginsSettings()
          }}
        />
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="text-xs text-foreground">
              {t('roan.automaticUpdates', 'Automatic updates')}
            </div>
            <div className="text-[11px] text-muted-foreground">
              {t(
                'roan.checkAutomaticallyAndLetMeKnowWhenAn',
                'Check automatically and let me know when an update is available.'
              )}
            </div>
          </div>
          <Switch
            checked={settings?.autoUpdateEnabled === true}
            onCheckedChange={(checked) => void patch({ autoUpdateEnabled: checked })}
          />
        </div>
      </section>

      <section
        className="space-y-2 rounded-lg border border-border p-4"
        data-testid="roan-about-section"
      >
        <h3 className="text-xs font-semibold text-foreground">{t('roan.about', 'About')}</h3>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0" role="status">
            <div className="text-xs text-foreground">
              {t('roan.productName', 'ROAN IDE')} {appVersion ?? '…'}
            </div>
            <div className="text-[11px] text-muted-foreground" data-testid="roan-update-status">
              {roanUpdateStatusText(updateStatus, t) || '\u00a0'}
            </div>
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            {updateStatus.state === 'available' && !manualMac ? (
              <Button
                type="button"
                size="xs"
                data-testid="roan-update-download"
                onClick={() => void window.api.updater.download().catch(() => {})}
              >
                {t('roan.download', 'Download')}
              </Button>
            ) : updateStatus.state === 'downloaded' ? (
              <Button
                type="button"
                size="xs"
                data-testid="roan-update-restart"
                disabled={updateStatus.installing}
                onClick={() => void window.api.updater.quitAndInstall().catch(() => {})}
              >
                {t('roan.restartToInstall', 'Restart to install')}
              </Button>
            ) : (
              <Button
                type="button"
                size="xs"
                variant="outline"
                data-testid="roan-update-check"
                disabled={updateStatus.state === 'checking' || updateStatus.state === 'downloading'}
                onClick={() => runUpdateCheck()}
              >
                {t('roan.checkForUpdates', 'Check for updates')}
              </Button>
            )}
            <OfficialInstallerButton
              key={targetVersion}
              version={targetVersion}
              testId="roan-update-manual-download"
              manualMac={manualMac}
            />
          </div>
        </div>
      </section>

      {message ? <div className="text-xs text-muted-foreground">{message}</div> : null}
      {error ? <div className="text-xs text-destructive">{error}</div> : null}
    </div>
  )
}
