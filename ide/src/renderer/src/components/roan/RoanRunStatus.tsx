import React, { useMemo, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  CirclePause,
  CircleX,
  Clock3,
  Monitor,
  Upload,
  LoaderCircle
} from 'lucide-react'
import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { formatRoanTime } from '../../../../shared/roan/utc-time'
import { Button } from '@/components/ui/button'
import type { RoanTaskDetail, RoanTaskEvent } from '../../../../shared/roan/types'
import {
  activity,
  duration,
  finishingLabel,
  isRunning,
  machineLabel,
  runStatus,
  since,
  time
} from './task-progress'
import { taskFailure, taskHistory } from './task-history'
import { mergeLabel } from './task-merge'
import { ADAPTER_LABELS } from './roan-pool-view'
import { memberQuotaWait, serverText } from './server-text'

import { useRunClock, useUtcDay } from './run-clock'

const noEvents: RoanTaskEvent[] = []

function Timing({
  task,
  events = noEvents,
  compact = false,
  detailed = false,
  recovery
}: {
  recovery?: React.ReactNode
  task: RoanTaskDetail
  events?: RoanTaskEvent[]
  compact?: boolean
  detailed?: boolean
}) {
  const t = useTranslate()
  const locale = useIntlLocale()
  const quotaWait = memberQuotaWait(task, t)
  const live = isRunning(task) && !quotaWait
  const current = useRunClock(live)
  const { start, at, action, stall } = useMemo(() => activity(task, events, t), [task, events, t])
  const end = live
    ? current
    : time(task.finished_at) || time(task.receipts?.findLast((r) => r.type === 'finished')?.ts)
  const elapsed = start && end ? duration(end - start, t) : ''
  const gap = current - at
  const idle = at > 0 && gap >= 300_000
  const warning =
    stall ||
    (idle
      ? t('roan.runIdle', 'No activity for {{minutes}} min', {
          minutes: uiNumberFormat().format(Math.floor(gap / 60000))
        })
      : '')
  const ago = at ? since(gap, locale) : ''
  if (compact) {
    return (
      <div className="flex max-w-full flex-wrap items-center gap-x-2 gap-y-1 text-xs tabular-nums text-muted-foreground">
        {elapsed && (
          <span className="inline-flex items-center gap-1">
            <Clock3 className="size-3" />
            {elapsed}
          </span>
        )}
        {(ago || warning) && (
          <span
            title={warning || undefined}
            className={warning ? 'inline-flex items-center gap-1 text-status-warning-text' : ''}
          >
            {warning && <span className="size-1.5 shrink-0 rounded-full bg-status-warning" />}
            {ago ? t('roan.runLast', 'Last activity {{ago}}', { ago }) : warning}
          </span>
        )}
      </div>
    )
  }
  const status = task.status
  const Icon = live
    ? LoaderCircle
    : status === 'succeeded'
      ? CheckCircle2
      : status === 'failed'
        ? CircleX
        : status === 'queued'
          ? Clock3
          : CirclePause
  const location = [machineLabel(task.worker_label), ADAPTER_LABELS[task.adapter ?? '']]
    .filter(Boolean)
    .join(' · ')
  const failure = status === 'failed' ? taskFailure(task, t) : ''
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2 text-sm font-medium tabular-nums">
          <Icon
            className={
              live
                ? 'size-4 motion-safe:animate-spin'
                : status === 'failed'
                  ? 'size-4 text-destructive'
                  : status === 'succeeded'
                    ? 'size-4 text-status-success'
                    : 'size-4 text-muted-foreground'
            }
          />
          {status !== 'queued' && quotaWait ? quotaWait : runStatus(status, t)}
          {elapsed && <span className="font-normal text-muted-foreground">· {elapsed}</span>}
        </div>
        {location && (
          <span className="flex min-w-0 items-center gap-1.5 text-muted-foreground">
            <Monitor className="size-3.5 shrink-0" />
            {location}
          </span>
        )}
      </div>
      {live &&
        !detailed &&
        (warning ? (
          <div className="flex items-start gap-1.5 text-status-warning-text">
            <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
            {warning}
          </div>
        ) : (
          <div>
            {action}
            {ago && <span className="text-muted-foreground"> · {ago}</span>}
          </div>
        ))}
      {recovery ?? (failure && <div className="text-destructive">{failure}</div>)}
      {status === 'queued' && (
        <div className="text-muted-foreground">
          {typeof task.queue_position === 'number' &&
            t('roan.queuePosition', 'Queue position {{value0}} · ', {
              value0: uiNumberFormat().format(task.queue_position)
            })}
          {serverText(task, 'queue_reason_text') ||
            t('roan.awaitingAssignment', 'Awaiting assignment')}{' '}
          {serverText(task, 'queue_note')}
        </div>
      )}
    </>
  )
}

export function RunListTiming({
  task,
  events
}: {
  task: RoanTaskDetail
  events?: RoanTaskEvent[]
}) {
  return isRunning(task) ? <Timing compact task={task} events={events} /> : null
}

export function RoanRunStatus({
  task,
  events,
  detailed,
  children,
  recovery
}: {
  recovery?: React.ReactNode
  task: RoanTaskDetail
  events?: RoanTaskEvent[]
  detailed?: boolean
  children?: React.ReactNode
}) {
  const t = useTranslate()
  const today = useUtcDay()
  const [expanded, setExpanded] = useState(false)
  const finishing = finishingLabel(task.finishing, t)
  const history = taskHistory(task, t)
  const merge = mergeLabel(task.merge, t)
  return (
    <section
      className="min-w-0 space-y-2.5 rounded-xl border border-border bg-card px-4 py-3 text-xs text-card-foreground [overflow-wrap:anywhere]"
      data-testid="roan-run-status"
    >
      {finishing ? (
        <div className="flex items-center gap-2 text-sm font-medium tabular-nums">
          <Upload className="size-4 shrink-0 text-primary" />
          {finishing}
        </div>
      ) : (
        <Timing task={task} events={events} detailed={detailed} recovery={recovery} />
      )}
      {merge && (
        <div className="border-t border-border/70 pt-2.5" data-testid="roan-merge-status">
          <span className="text-muted-foreground">
            {t('roan.mergeAndRelease', 'Merge and release')} ·{' '}
          </span>
          {merge}
        </div>
      )}
      {!detailed && history.length > 0 && (
        <div className="space-y-2 border-t border-border/70 pt-2.5">
          {history.length > 3 && (
            <Button
              type="button"
              variant="link"
              size="xs"
              className="h-auto px-0 text-muted-foreground"
              aria-expanded={expanded}
              onClick={() => setExpanded(!expanded)}
            >
              {expanded
                ? t('roan.runCollapse', 'Show only the latest three')
                : t('roan.runEarlier', 'Show earlier events ({{n}})', {
                    n: uiNumberFormat().format(history.length - 3)
                  })}
            </Button>
          )}
          <ol className="space-y-1.5 text-muted-foreground">
            {(expanded ? history : history.slice(-3)).map(({ at, text }, i) => (
              <li key={`${at}-${i}`} className="flex items-baseline gap-3">
                <time className="shrink-0 tabular-nums" dateTime={new Date(at).toISOString()}>
                  {formatRoanTime(at, today)}
                </time>
                <span>{text}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
      {children}
    </section>
  )
}
