import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { formatUiNarrowRelativeTime } from '@/i18n/relative-time-format'
import { useTranslate } from '@/i18n/use-translate'
import React, { useCallback, useEffect, useState } from 'react'
import { pollRoan } from './roan-poll'
import { Button } from '@/components/ui/button'
import type { RoanWorker } from '../../../../shared/roan/types'
import { RoanExecutorBadges, RoanPoolSummary } from './RoanPoolSummary'

/** 算力池：只读视图，读取 /v1/workers。 */
export function RoanWorkersPanel({ compact = false }: { compact?: boolean }): React.JSX.Element {
  const t = useTranslate()

  const [workers, setWorkers] = useState<RoanWorker[]>([])
  const [diskFreeMb, setDiskFreeMb] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      const res = await window.api.roan.listWorkers()
      if (res.ok) {
        setWorkers(res.workers ?? [])
        setDiskFreeMb(res.server?.disk_free_mb ?? null)
        setError(null)
      } else {
        setError(
          res.errorMsg ||
            res.errorCode ||
            t('roan.couldntLoadComputePool', 'Couldn’t load compute pool')
        )
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setLoading(false)
  }, [])

  useEffect(() => pollRoan(refresh, 10000), [refresh])

  const number = uiNumberFormat()
  const online = workers.filter((w) => w.status === 'online').length

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-xs font-semibold text-foreground">
            {t('roan.computePoolReadOnly', 'Compute pool (read-only)')}
            <span className="ml-2 font-normal text-muted-foreground">
              {t('roan.online', 'Online')} {number.format(online)} {t('roan.label', '/')}{' '}
              {number.format(workers.length)} {t('roan.workers', 'terminals')}
              {diskFreeMb != null
                ? t('roan.roanOSDiskSpaceLeftMB', ' · ROAN OS disk space left {{value0}} MB', {
                    value0: number.format(Math.round(diskFreeMb))
                  })
                : ''}
            </span>
          </div>
          <div className="text-[11px] text-muted-foreground">
            {t(
              'roan.readOnlyDataFromROANOSV1Workers',
              'Read-only data from ROAN OS /v1/workers. Terminal status can’t be changed here.'
            )}
          </div>
        </div>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={loading}
          onClick={() => void refresh()}
        >
          {loading ? t('roan.refreshing', 'Refreshing…') : t('roan.refresh', 'Refresh')}
        </Button>
      </div>

      {error ? <div className="text-xs text-destructive">{error}</div> : null}

      {workers.length > 0 ? <RoanPoolSummary workers={workers} /> : null}

      {workers.length === 0 && !error ? (
        <div className="rounded-lg border border-border px-4 py-8 text-center text-xs text-muted-foreground">
          {t('roan.noTerminalsYet', 'No terminals yet')}
        </div>
      ) : null}

      <div className={`min-h-0 flex-1 overflow-auto ${compact ? '' : ''}`}>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          {workers.map((w) => {
            const statusTone =
              w.status === 'online'
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'
                : w.status === 'revoked'
                  ? 'bg-destructive/15 text-destructive'
                  : 'bg-muted text-muted-foreground'
            const running = w.running ?? w.slot_running ?? 0
            const total = w.slot_total ?? w.slots?.reduce((n, s) => n + (s.slots ?? 0), 0) ?? 0
            return (
              <div
                key={w.id}
                className="flex min-w-0 flex-col gap-2 rounded-lg border border-border p-3"
              >
                <div className="flex items-center gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-xs font-semibold text-foreground">
                      {w.worker_label || w.name || w.id}
                    </div>
                    <div className="truncate font-mono text-[11px] text-muted-foreground">
                      {w.host || w.id}
                    </div>
                  </div>
                  <span
                    className={`rounded-full px-1.5 py-0.5 text-[10px] font-medium ${statusTone}`}
                  >
                    {w.status === 'online'
                      ? t('roan.online', 'Online')
                      : w.status === 'revoked'
                        ? t('roan.revoked', 'Revoked')
                        : t('roan.offline', 'Offline')}
                  </span>
                </div>
                <div className="flex flex-wrap gap-1">
                  {(w.adapters ?? []).map((a) => (
                    <span
                      key={a}
                      className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground"
                    >
                      {a}
                    </span>
                  ))}
                  {w.no_usable_executor ? (
                    <span className="rounded border border-destructive/40 px-1.5 py-0.5 text-[10px] text-destructive">
                      {t('roan.noExecutorsAvailable', 'No executors available')}
                    </span>
                  ) : null}
                </div>
                <RoanExecutorBadges worker={w} />
                <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                  <div>
                    {t('roan.slots', 'Slots · ')}
                    <span className="text-foreground">
                      {number.format(running)}/{number.format(total)}
                    </span>
                  </div>
                  <div>
                    {t('roan.heartbeat', 'Heartbeat · ')}
                    <span className="text-foreground">
                      {w.heartbeat_age_s != null
                        ? formatUiNarrowRelativeTime(-w.heartbeat_age_s, 'second')
                        : '—'}
                    </span>
                  </div>
                </div>
                {w.slots && w.slots.length > 0 ? (
                  <div className="space-y-1">
                    {w.slots.map((s) => (
                      <div key={s.adapter} className="flex items-center gap-2 text-[11px]">
                        <span className="w-24 shrink-0 truncate text-muted-foreground">
                          {s.adapter}
                        </span>
                        <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full rounded-full bg-primary"
                            style={{
                              width: `${s.slots > 0 ? Math.min(100, Math.round((s.running / s.slots) * 100)) : 0}%`
                            }}
                          />
                        </div>
                        <span className="shrink-0 text-muted-foreground">
                          {s.running}/{s.slots}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
                {w.running_tasks && w.running_tasks.length > 0 ? (
                  <div className="space-y-0.5 text-[11px]">
                    <div className="text-muted-foreground">
                      {t('roan.runningTasks', 'Running tasks')}
                    </div>
                    {w.running_tasks.map((task) => (
                      <div key={task.id} className="truncate font-mono text-foreground">
                        {task.title || task.id}
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}
