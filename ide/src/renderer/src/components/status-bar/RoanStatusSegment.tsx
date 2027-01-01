import { useTranslate } from '@/i18n/use-translate'
import { LogIn } from 'lucide-react'
import React, { useEffect } from 'react'
import { cn } from '@/lib/class-names'
import { roanUi } from '@/components/roan/roan-ui-state'
import {
  initRoanAuth,
  roanIdentityLabel,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'

export function RoanStatusSegment(): React.JSX.Element | null {
  const t = useTranslate()

  const auth = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
  }, [])

  if (typeof window === 'undefined' || !window.api?.roan || auth.loading) {
    return null
  }
  const status = auth.status
  const connected = roanAuthIsConnected(status)
  const needsLogin = !status?.configured || status.errorCode === 'UNAUTHORIZED'
  const label = needsLogin
    ? t('roan.statusSignIn', 'Sign in to ROAN OS')
    : connected && status
      ? roanIdentityLabel(status, t)
      : t('roan.disconnected', 'Disconnected')
  return (
    <button
      type="button"
      data-testid="roan-status"
      data-connected={connected ? 'true' : 'false'}
      title={
        connected || needsLogin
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
      className={cn(
        'inline-flex h-5 min-w-0 cursor-pointer items-center gap-1.5 rounded px-1 text-xs transition-colors hover:bg-accent hover:text-foreground',
        needsLogin
          ? 'font-medium text-theme-accent underline underline-offset-2'
          : 'text-muted-foreground'
      )}
    >
      {needsLogin ? (
        <LogIn aria-hidden className="size-3.5 shrink-0" />
      ) : (
        <span
          className={cn(
            'size-1.5 shrink-0 rounded-full',
            connected ? 'bg-emerald-500' : 'bg-muted-foreground/50'
          )}
        />
      )}
      <span className="truncate">{label}</span>
    </button>
  )
}
