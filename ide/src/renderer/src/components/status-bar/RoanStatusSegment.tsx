import { useTranslate } from '@/i18n/use-translate'
import { LogIn } from 'lucide-react'
import React, { useEffect } from 'react'
import { cn } from '@/lib/class-names'
import { roanUi } from '@/components/roan/roan-ui-state'
import {
  initRoanAuth,
  roanIdentity,
  roanIdentityLabel,
  roanAuthIsConnected,
  useRoanAuth,
  type RoanIdentity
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
      {connected && status && !needsLogin ? (
        <IdentityLine {...roanIdentity(status, t)} />
      ) : (
        <span className="truncate">{label}</span>
      )}
    </button>
  )
}

// One clipped line. The email gives way first, down to its basis. Then the site, and after it the
// role, wrap out of view.
function IdentityLine({ name, email, role, site }: RoanIdentity): React.JSX.Element {
  return (
    <span className="flex h-5 min-w-0 flex-wrap content-start overflow-hidden leading-5 whitespace-pre">
      <span className="max-w-48 min-w-0 truncate">{name}</span>
      <span
        data-identity-email=""
        className="max-w-max min-w-0 flex-[1_1_5rem] overflow-hidden text-ellipsis"
      >
        {` · ${email}`}
      </span>
      {role && <span>{` · ${role}`}</span>}
      <span data-identity-site="">{` · ${site}`}</span>
    </span>
  )
}
