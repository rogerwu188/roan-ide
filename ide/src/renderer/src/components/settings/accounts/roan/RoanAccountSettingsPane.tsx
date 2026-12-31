import { Check, CircleUserRound } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { translate } from '@/i18n/i18n'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { roanAuthIsConnected, useRoanAuth } from '@/components/roan/roan-auth-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { RoanConsoleRow } from './RoanConsoleRow'

export function accountStatusCopy(
  state: 'local' | 'unconfigured' | 'connected' | 'reconnect-required' | undefined,
  email: string | undefined,
  t: Translate = translate
): string {
  if (state === 'connected') {
    return email ?? t('auto.components.settings.roanAccount.connected', 'Connected')
  }
  if (state === 'reconnect-required') {
    return t(
      'auto.components.settings.roanAccount.reconnectRequired',
      'Your session expired. Sign in again to use cloud features.'
    )
  }
  if (state === 'unconfigured') {
    return t(
      'auto.components.settings.roanAccount.unavailable',
      'ROAN IDE sign-in is unavailable in this build.'
    )
  }
  if (state === 'local') {
    return t(
      'auto.components.settings.roanAccount.signedOut',
      'Sign in to extend ROAN IDE with cloud features, including Artifacts and ROAN IDE Relay.'
    )
  }
  return t('auto.components.settings.roanAccount.checking', 'Checking account status…')
}

export function RoanAccountHeader({
  name,
  connected,
  line,
  children
}: {
  name: string | undefined
  connected: boolean
  line: string
  children: React.ReactNode
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <div className="flex flex-wrap items-center gap-4">
      <div className="flex size-11 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground">
        <CircleUserRound className="size-5" />
      </div>
      <div className="min-w-0 grow basis-48 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm font-medium">
            {name?.trim() || t('auto.components.settings.roanAccount.account', 'ROAN IDE account')}
          </p>
          {connected ? (
            <Badge variant="outline" className="text-[11px] text-muted-foreground">
              <Check />
              {t('auto.components.settings.roanAccount.connected', 'Connected')}
            </Badge>
          ) : null}
        </div>
        <p className="text-xs text-muted-foreground wrap-anywhere">{line}</p>
      </div>
      {children}
    </div>
  )
}

export function RoanAccountSettingsPane(): React.JSX.Element {
  const t = useTranslate()
  const { status, loading } = useRoanAuth()
  const connected = roanAuthIsConnected(status)
  const me = status?.me
  return (
    <div className="space-y-5">
      <RoanAccountHeader
        name={me?.name ?? me?.email}
        connected={connected}
        line={[me?.email, status?.baseUrl].filter(Boolean).join(' · ')}
      >
        {!connected && (
          <Button disabled={loading} onClick={() => roanUi.openLogin()}>
            {t('phoneChat.signIn', 'Sign in to ROAN OS')}
          </Button>
        )}
      </RoanAccountHeader>
      {connected && <RoanConsoleRow key={status?.reviewOwner ?? status?.baseUrl} />}
    </div>
  )
}
