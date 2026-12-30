import { useTranslate } from '@/i18n/use-translate'
import React, { useEffect } from 'react'
import { cn } from '@/lib/class-names'
import { roanUi } from '@/components/roan/roan-ui-state'
import {
  initRoanAuth,
  roanIdentityLabel,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'

/** 底部状态栏常显 ROAN 调度中心连接状态：身份与服务器 / 未连接。 */
export function RoanStatusSegment(): React.JSX.Element | null {
  const t = useTranslate()

  const auth = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
  }, [])

  if (typeof window === 'undefined' || !window.api?.roan) {
    return null
  }
  const status = auth.status
  const connected = roanAuthIsConnected(status)
  const label =
    connected && status ? roanIdentityLabel(status, t) : t('roan.disconnected', 'Disconnected')
  return (
    <button
      type="button"
      data-testid="roan-status"
      data-connected={connected ? 'true' : 'false'}
      title={
        connected
          ? label
          : t(
              'roan.disconnectedFromROANOSClickToSignIn',
              'Disconnected from ROAN OS. Click to sign in.'
            )
      }
      onClick={() => {
        if (connected) {
          roanUi.openPanel('tasks')
        } else {
          roanUi.openLogin()
        }
      }}
      className="inline-flex h-5 min-w-0 cursor-pointer items-center gap-1.5 rounded px-1 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
    >
      <span
        className={cn(
          'size-1.5 shrink-0 rounded-full',
          connected ? 'bg-emerald-500' : 'bg-muted-foreground/50'
        )}
      />
      <span className="truncate">{label}</span>
    </button>
  )
}
