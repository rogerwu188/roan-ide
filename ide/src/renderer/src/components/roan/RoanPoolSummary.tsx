import type React from 'react'
import { Cloud, CodeXml, ContactRound, Monitor } from 'lucide-react'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { formatUiRelativeTime } from '@/i18n/relative-time-format'
import { useIntlLocale, useTranslate, type Translate } from '@/i18n/use-translate'
import { cn } from '@/lib/class-names'
import type { PoolChannel } from '../../../../shared/roan/pool-summary'
import { PROVIDER_NAMES, type poolView } from './roan-pool-view'
import { serverText } from './server-text'

type Pool = ReturnType<typeof poolView>
type Terminal = Pool['terminals'][number]
const taskLimit = 3
const card = 'min-w-0 rounded-lg border border-border bg-card p-3 text-xs text-card-foreground'
const grid = 'grid grid-cols-1 gap-3 @lg:grid-cols-2 @3xl:grid-cols-3'
const title = 'mb-2 text-sm font-semibold text-foreground'
const success = 'text-emerald-700 dark:text-emerald-300'
const warning = 'text-amber-800 dark:text-amber-300'
const muted = 'text-muted-foreground'
const channelTone = {
  ok: success,
  quota: warning,
  waiting: warning,
  error: 'text-destructive',
  off: muted
}

function AccessIcon({ kind, small = false }: { kind: 'api' | 'subscription'; small?: boolean }) {
  const api = kind === 'api'
  const Icon = api ? CodeXml : ContactRound
  return (
    <span
      aria-hidden="true"
      className={cn(
        'grid shrink-0 place-items-center',
        small ? 'size-4' : 'size-8',
        api
          ? 'bg-[#E3F6FA] text-[#0891B2] dark:bg-cyan-950 dark:text-cyan-300'
          : 'rounded-full bg-[#FAE8FC] text-[#A21CAF] dark:bg-fuchsia-950 dark:text-fuchsia-300',
        api && (small ? 'rounded-xs' : 'rounded-md')
      )}
    >
      <Icon className={small ? 'size-3' : api ? 'size-5' : 'size-4'} />
    </span>
  )
}

function channelStatus(channel: PoolChannel, t: Translate, locale: string) {
  const labels = {
    ok: t('roan.available', 'Available'),
    off: t('roan.poolOff', 'Disabled'),
    error: t('roan.poolError', 'Error'),
    quota: t('roan.poolQuota', 'Quota used up'),
    waiting: t('roan.waiting', 'Waiting')
  }
  return (/^(zh|en)/.test(locale) && serverText(channel, 'status_label')) || labels[channel.status]
}

function ChannelCard({ channel }: { channel: PoolChannel }) {
  const t = useTranslate()
  const locale = useIntlLocale()
  return (
    <div className={card}>
      <div className="flex items-center gap-2">
        <AccessIcon kind="api" />
        <div className="min-w-0 flex-1 break-words">
          <div className="font-semibold text-[#0E7490] dark:text-cyan-200">{channel.name}</div>
          <div className="mt-0.5 text-muted-foreground">{channel.kind_label || channel.kind}</div>
        </div>
        <span className={channelTone[channel.status]}>● {channelStatus(channel, t, locale)}</span>
      </div>
      <div className="mt-3 flex flex-wrap gap-1.5">
        {channel.models?.length ? (
          channel.models.map((model) => (
            <span key={model.id} className="max-w-full rounded bg-muted px-2 py-1 break-words">
              {model.name || model.id}
            </span>
          ))
        ) : (
          <span className={muted}>{t('roan.poolNoModels', 'No models available')}</span>
        )}
      </div>
    </div>
  )
}

function TerminalAccess({ row }: { row: Terminal['access'][number] }) {
  const t = useTranslate()
  const locale = useIntlLocale()
  const labels = {
    subscription: t('roan.poolSubscription', 'Subscription account'),
    api: t('roan.poolSiteApi', 'Using this site’s API'),
    signed_out: t('roan.poolSignedOut', 'Signed out'),
    quota: t('roan.poolQuota', 'Quota used up'),
    off: t('roan.poolOff', 'Disabled'),
    offline: t('roan.offline', 'Offline'),
    unknown: t('roan.unknown', 'Unknown')
  }
  const label = (/^(zh|en)/.test(locale) && serverText(row.info, 'label')) || labels[row.state]
  const expiredText = t('roan.poolExpired', 'Sign-in expired')
  if (label === expiredText || /expired|invalid|sign in again/i.test(row.info?.label_en ?? '')) {
    return <span className="text-destructive">{expiredText}</span>
  }
  const method = row.state === 'subscription' || row.state === 'api' ? row.state : null
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5',
        row.state === 'quota' ? warning : method ? 'text-foreground' : muted
      )}
      title={row.state === 'quota' ? (row.capacity?.recovery ?? undefined) : undefined}
    >
      {method && <AccessIcon kind={method} small />}
      {label}
    </span>
  )
}

function TerminalCard({ terminal }: { terminal: Terminal }) {
  const t = useTranslate()
  const number = uiNumberFormat()
  const { name, detail, age, online, access, total, running, tasks } = terminal
  const Icon = detail?.type === 'cloud' ? Cloud : Monitor
  return (
    <div className={card}>
      <div className="flex items-center gap-2">
        <Icon
          className="size-5 shrink-0 text-[#3B5168] dark:text-slate-300"
          aria-label={
            detail?.type === 'cloud'
              ? t('roan.poolCloud', 'Cloud terminal')
              : t('roan.poolPhysical', 'Physical terminal')
          }
        />
        <span className="min-w-0 flex-1 break-words font-semibold text-[#3B5168] dark:text-slate-200">
          {name}
          {detail?.number != null && (
            <span className="ml-2 font-normal text-muted-foreground">
              {typeof detail.number === 'number' ? '#' : ''}
              {detail.number}
            </span>
          )}
        </span>
        <span className={online ? success : muted}>
          ● {online ? t('roan.online', 'Online') : t('roan.offline', 'Offline')}
        </span>
      </div>
      <div className="my-3 space-y-1.5">
        {access
          .filter(
            ({ provider, info, capacity }) =>
              provider !== 'gemini' ||
              (info && info.state !== 'unknown') ||
              (capacity && capacity.kind !== 'absent')
          )
          .map((row) => (
            <div key={row.provider} className="flex flex-wrap items-center justify-between gap-x-2">
              <span>{PROVIDER_NAMES[row.provider]}</span>
              <TerminalAccess row={row} />
            </div>
          ))}
      </div>
      <div className="flex flex-wrap justify-between gap-1 border-t border-border pt-2 text-muted-foreground">
        <span>
          {t('roan.poolOccupied', 'Slots in use {{used}} / {{total}}', {
            used: number.format(running),
            total: number.format(total)
          })}
        </span>
        {age != null && (
          <span>
            {age < 60
              ? t('roan.poolSeconds', 'Last online {{seconds}}s ago', {
                  seconds: number.format(Math.floor(age))
                })
              : t('roan.poolLastOnline', 'Last online {{time}}', {
                  time: formatUiRelativeTime(-age * 1000)
                })}
          </span>
        )}
      </div>
      {tasks.length > 0 && (
        <div className="mt-2 space-y-1">
          <div className={muted}>{t('roan.runningTasks', 'Running tasks')}</div>
          {tasks.slice(0, taskLimit).map((task) => (
            <div key={task.id} className="truncate" title={task.title}>
              {task.title || task.id}
            </div>
          ))}
          {tasks.length > taskLimit && (
            <div className={muted}>
              {t('roan.poolMoreTasks', '{{remaining}} more', {
                remaining: number.format(tasks.length - taskLimit)
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export function RoanPoolSummary({
  view,
  channels,
  admin
}: {
  view: Pool
  channels?: PoolChannel[]
  admin: boolean
}): React.JSX.Element {
  const t = useTranslate()
  const number = uiNumberFormat()
  return (
    <div className="min-h-0 flex-1 space-y-5 overflow-auto" data-testid="roan-pool-summary">
      {channels && (
        <section>
          <h2 className={title}>{t('roan.poolChannels', 'API channels')}</h2>
          {channels.length ? (
            <div className="grid grid-cols-1 gap-3 @xl:grid-cols-2">
              {channels.map((channel) => (
                <ChannelCard key={channel.id} channel={channel} />
              ))}
            </div>
          ) : (
            <p className={card + ' text-muted-foreground'}>
              {admin
                ? t(
                    'roan.poolAddChannel',
                    'No API channels yet. Add one under Model access in the admin console.'
                  )
                : t('roan.poolNoChannels', 'No API channels yet')}
            </p>
          )}
        </section>
      )}
      <section>
        <h2 className={title}>{t('roan.poolSubscriptions', 'Subscription accounts')}</h2>
        <div className={grid}>
          {view.subscriptions.map(({ provider, signedIn, idle }) => (
            <div key={provider} className={card + ' flex items-center gap-2.5'}>
              <AccessIcon kind="subscription" />
              <div className="min-w-0">
                <div className="font-semibold text-[#A21CAF] dark:text-fuchsia-300">
                  {PROVIDER_NAMES[provider]}
                </div>
                <div className="mt-1 text-muted-foreground">
                  {t('roan.poolLogins', 'Terminals signed in {{signedIn}} · Free slots {{idle}}', {
                    signedIn: number.format(signedIn),
                    idle: number.format(idle)
                  })}
                </div>
              </div>
            </div>
          ))}
        </div>
      </section>
      <section>
        <h2 className={title}>{t('roan.poolTerminals', 'Terminals')}</h2>
        {view.terminals.length ? (
          <div className={cn(grid, 'items-start')}>
            {view.terminals.map((terminal) => (
              <TerminalCard key={terminal.host} terminal={terminal} />
            ))}
          </div>
        ) : (
          <p className={card + ' text-muted-foreground'}>
            {t('roan.noTerminalsYet', 'No terminals yet')}
          </p>
        )}
      </section>
    </div>
  )
}
