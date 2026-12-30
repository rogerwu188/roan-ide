import { openPoolFromAccount } from '@/components/native-chat/host-access/native-pool-action'
import { appStoreActions } from '@/store/actions'
import { useTranslate } from '@/i18n/use-translate'
import { useState } from 'react'
import { toast } from 'sonner'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { roanAuthHost, roanAuthIsConnected, useRoanAuth } from '@/components/roan/roan-auth-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import {
  canRunRoanNative,
  isRoanExecutionAdmin
} from '../../../../../../shared/roan/execution-policy'
import { SettingsGroup } from '../../section-layout/SettingsGroup'

/** Keep provider rosters and account actions unmounted until the desktop has verified access. */
export function RoanAccountAccess({ children }: { children: React.ReactNode }): React.JSX.Element {
  const t = useTranslate()

  const { loading, status } = useRoanAuth()
  const [saving, setSaving] = useState(false)
  if (typeof window === 'undefined' || !window.api?.roan || isWebClientLocation()) {
    return <>{children}</>
  }
  const enabled = canRunRoanNative(status)
  const admin = isRoanExecutionAdmin(status)
  const connected = roanAuthIsConnected(status)
  const toggle = async (checked: boolean): Promise<void> => {
    if (!admin || saving) {
      return
    }
    setSaving(true)
    try {
      // onAuthChanged, including changes in other windows, owns the effective state.
      const updated = await window.api.roan.updateSettings({ localExecutionEnabled: checked })
      if (updated.localExecutionEnabled !== checked) {
        toast.error(
          t(
            'roan.executionPermissionsChangedVerifyYourROANOSAccount',
            'Execution permissions changed. Verify your ROAN OS account again.'
          )
        )
      }
    } catch {
      toast.error(
        t(
          'roan.cantChangeLocationCheckYourROANOSConnection',
          'Can’t change location. Check your ROAN OS connection and admin permissions.'
        )
      )
    } finally {
      setSaving(false)
    }
  }
  return (
    <div className="space-y-6">
      <SettingsGroup id="accounts-roan-execution">
        <div className="flex flex-wrap items-center gap-3 py-4">
          <div className="min-w-0 flex-1 basis-56 space-y-1">
            <h3 className="font-semibold text-settings-heading">
              {t('roan.roanComputePool', 'ROAN compute pool')}
            </h3>
            <p className="text-settings-detail text-muted-foreground [overflow-wrap:anywhere]">
              {loading
                ? t('roan.checkingExecutionPermissions', 'Checking execution permissions…')
                : connected
                  ? t(
                      'roan.workbenchTasksRunOnROANOSAndUse',
                      '{{value0}} · Workbench tasks run on ROAN OS and use ROAN quota.',
                      { value0: roanAuthHost(status?.baseUrl) }
                    )
                  : t(
                      'roan.signInToROANOSInYourBrowser',
                      'Sign in to ROAN OS in your browser to send tasks.'
                    )}
            </p>
          </div>
          {connected && (
            <Button
              size="toolbar"
              onClick={() => {
                openPoolFromAccount()
                appStoreActions.closeSettingsPage()
              }}
            >
              {t('roan.usePool', 'Use compute pool')}
            </Button>
          )}
          {!loading && !connected && (
            <Button size="toolbar" onClick={() => roanUi.openLogin()}>
              {t('roan.signInViaBrowser', 'Sign in via browser')}
            </Button>
          )}
        </div>
        {admin && (
          <div className="flex items-center justify-between gap-3 border-t border-border py-4">
            <div className="min-w-0 flex-1 space-y-1">
              <label className="text-settings-heading" htmlFor="roan-native-execution">
                {t('roan.allowLocalAndSSHExecution', 'Allow local and SSH execution')}
              </label>
              <p className="text-settings-detail text-muted-foreground">
                {t(
                  'roan.thisSessionOnlyAllowsFileAccessAndCommands',
                  'This session only. Allows file access and commands on the selected host. Personal accounts use their own quota.'
                )}
              </p>
            </div>
            <Switch
              id="roan-native-execution"
              aria-label={t('roan.allowLocalAndSSHExecution', 'Allow local and SSH execution')}
              checked={enabled}
              disabled={saving}
              onCheckedChange={(next) => void toggle(next)}
            />
          </div>
        )}
      </SettingsGroup>
      {enabled && children}
    </div>
  )
}
