import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { RoanMarkTile } from '@/components/icons/RoanMark'
import { RoanLoginPanel } from './RoanLoginPanel'
import { applyRoanAuthStatus } from './roan-auth-state'

/** 启动登录门：未登录时占据整个窗口，不进入上游界面。 */
export function RoanLoginGate({
  auth,
  notice
}: {
  auth: RoanAuthStatus | null
  notice?: string | null
}): React.JSX.Element {
  const t = useTranslate()

  return (
    <div
      className="flex h-screen overflow-y-auto w-full flex-col items-center justify-center-safe gap-6 bg-background p-6 text-foreground"
      data-testid="roan-login-gate"
    >
      <div className="flex flex-col items-center gap-2">
        <RoanMarkTile className="size-12 rounded-xl shadow-sm" />
        <div className="text-lg font-semibold tracking-tight">
          {t('roan.productName', 'ROAN IDE')}
        </div>
        <div className="text-xs text-muted-foreground">
          {t('roan.connectToROANOSToGetStarted', 'Connect to ROAN OS to get started')}
        </div>
      </div>
      {notice ? (
        <div
          className="w-full max-w-md rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          role="alert"
          data-testid="roan-login-notice"
        >
          {notice}
        </div>
      ) : null}
      <RoanLoginPanel auth={auth} autoFocus onAuth={(status) => applyRoanAuthStatus(status)} />
      <div className="text-[11px] text-muted-foreground">
        {t(
          'roan.defaultROANOSServerHttpsAgentsRoanLife',
          'Default ROAN OS server http://127.0.0.1:8787'
        )}
      </div>
    </div>
  )
}

export function RoanBootScreen(): React.JSX.Element {
  const t = useTranslate()

  return (
    <div
      className="flex min-h-screen w-full flex-col items-center justify-center gap-3 bg-background text-foreground"
      data-testid="roan-boot"
    >
      <RoanMarkTile className="size-12 rounded-xl shadow-sm" />
      <div className="text-sm font-semibold tracking-tight">
        {t('roan.productName', 'ROAN IDE')}
      </div>
      <div className="text-xs text-muted-foreground">
        {t('roan.checkingSignInStatus', 'Checking sign-in status…')}
      </div>
    </div>
  )
}
