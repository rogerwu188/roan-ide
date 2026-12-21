import React, { useCallback, useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { roanIdentityLabel } from './roan-auth-state'
import { Switch } from '@/components/ui/switch'
import type { RoanAuthStatus, RoanSettings } from '../../../../shared/roan/types'
import type { UpdateStatus } from '../../../../shared/updater/update-status-types'
import { ROAN_STAGING_TEXT, roanUpdateFailureHint } from '../../../../shared/updater/roan-update'
import { OfficialInstallerButton } from '../maintenance/update-card/OfficialInstallerButton'
import { runUpdateCheck } from '@/components/settings/updates/run-update-check'
import { MarketplaceAccess } from '../plugins/list/MarketplaceAccess'
import { openPluginsSettings } from '../settings/navigation/open-plugins-settings'
import { roanUi } from './roan-ui-state'

/** ROAN「关于」里的更新状态灰字：只有确实有新版本才提示下载；无更新/失败都只显示灰字。 */
function roanUpdateStatusText(status: UpdateStatus): string {
  switch (status.state) {
    case 'idle':
      return ''
    case 'checking':
      return '正在检查更新…'
    case 'not-available':
      return status.checkFailed ? '暂时无法检查更新' : '已是最新版本'
    case 'available':
      return `有新版本 ${status.version}`
    case 'downloading':
      return status.percent >= 100
        ? ROAN_STAGING_TEXT
        : `正在下载 ${status.version}（${status.percent}%）`
    case 'downloaded':
      return status.installing ? '正在准备重启安装…' : `${status.version} 已下载，待重启安装`
    case 'error':
      return roanUpdateFailureHint(status.message)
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

  const patch = useCallback(async (p: Partial<RoanSettings>) => {
    setError(null)
    try {
      const next = await window.api.roan.updateSettings(p)
      setSettings(next)
      setMessage('已保存')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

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
        <h3 className="text-xs font-semibold text-foreground">登录</h3>
        {auth?.configured ? (
          <>
            <div className="break-words text-xs text-muted-foreground">
              {roanIdentityLabel(auth)}
            </div>
            {auth.errorMsg ? (
              <div className="text-xs text-destructive">登录校验失败：{auth.errorMsg}</div>
            ) : null}
            <div className="flex gap-2 pt-1">
              <Button type="button" size="xs" variant="outline" onClick={() => roanUi.openLogin()}>
                切换服务器或账号
              </Button>
              <Button type="button" size="xs" variant="ghost" onClick={() => void logout()}>
                退出登录
              </Button>
            </div>
          </>
        ) : (
          <div className="space-y-2">
            <div className="text-xs text-muted-foreground">尚未登录调度中心。</div>
            <Button type="button" size="xs" onClick={() => roanUi.openLogin()}>
              登录
            </Button>
          </div>
        )}
      </section>

      <section className="space-y-3 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">高级设置</h3>
        <MarketplaceAccess
          onBrowse={() => {
            roanUi.closePanel()
            openPluginsSettings()
          }}
        />
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="text-xs text-foreground">自动更新</div>
            <div className="text-[11px] text-muted-foreground">
              默认关闭；开启后从 ROAN IDE 下载目录检查新版本，检查失败不弹窗。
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
        <h3 className="text-xs font-semibold text-foreground">关于</h3>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0" role="status">
            <div className="text-xs text-foreground">ROAN IDE {appVersion ?? '…'}</div>
            <div className="text-[11px] text-muted-foreground" data-testid="roan-update-status">
              {roanUpdateStatusText(updateStatus) || '\u00a0'}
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
                下载
              </Button>
            ) : updateStatus.state === 'downloaded' ? (
              <Button
                type="button"
                size="xs"
                data-testid="roan-update-restart"
                disabled={updateStatus.installing}
                onClick={() => void window.api.updater.quitAndInstall().catch(() => {})}
              >
                重启安装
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
                检查更新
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
