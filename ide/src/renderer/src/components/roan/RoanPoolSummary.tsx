import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import type { RoanWorker } from '../../../../shared/roan/types'
import {
  POOL_ADAPTERS,
  adapterLabel,
  executorState,
  kindText,
  summarizePool,
  type ExecutorKind
} from './roan-pool-view'

const TONE: Record<ExecutorKind, string> = {
  ok: 'border-emerald-500/40 text-emerald-700 dark:text-emerald-400',
  busy: 'border-sky-500/40 text-sky-700 dark:text-sky-400',
  quota: 'border-amber-500/50 text-amber-700 dark:text-amber-400',
  auth: 'border-destructive/50 text-destructive',
  offline: 'border-border text-muted-foreground',
  down: 'border-destructive/40 text-destructive',
  unknown: 'border-destructive/40 text-destructive',
  absent: 'border-dashed border-border text-muted-foreground'
}

const ORDER: ExecutorKind[] = ['quota', 'auth', 'down', 'unknown', 'busy', 'absent']

/** 算力池汇总：在线/总机器、空闲/总工位，Claude / Codex / Gemini 分开。 */
export function RoanPoolSummary({ workers }: { workers: RoanWorker[] }): React.JSX.Element {
  const t = useTranslate()

  const s = summarizePool(workers)
  const number = uiNumberFormat()
  return (
    <div className="flex flex-col gap-2" data-testid="roan-pool-summary">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>
          {t('roan.onlineTerminals', 'Online terminals')}{' '}
          <b className="font-semibold text-foreground">{number.format(s.machinesOnline ?? 0)}</b>{' '}
          {t('roan.label', '/')}{' '}
          <b className="font-semibold text-foreground">
            {number.format(s.machinesTotal ?? 0)}
          </b>{' '}
        </span>
        <span>
          {t('roan.freeSlots', 'Free slots')}{' '}
          <b className="font-semibold text-foreground">{number.format(s.idle ?? 0)}</b>{' '}
          {t('roan.label', '/')}{' '}
          <b className="font-semibold text-foreground">{number.format(s.total ?? 0)}</b>
          <span className="ml-1">{t('roan.onlineTerminals345', '(online terminals)')}</span>
        </span>
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
        {s.adapters.map((a) => {
          const connected = Object.entries(a.machines).some(([k, n]) => k !== 'absent' && n)
          return (
            <div
              key={a.adapter}
              className="flex min-w-0 flex-col gap-1 rounded-md border border-border px-2.5 py-2"
              data-testid={`roan-pool-adapter-${a.adapter}`}
            >
              <div className="flex items-baseline gap-2">
                <span className="text-xs font-semibold text-foreground">
                  {adapterLabel(a.adapter)}
                </span>
                <span className="ml-auto shrink-0 text-[11px] text-muted-foreground">
                  {connected ? (
                    <>
                      {t('roan.free', 'Free')}{' '}
                      <span className="text-foreground">{number.format(a.idle ?? 0)}</span>/
                      {number.format(a.total ?? 0)}
                    </>
                  ) : (
                    t('roan.notConnected', 'Not connected')
                  )}
                </span>
              </div>
              {connected ? (
                <div className="flex flex-wrap gap-1">
                  {ORDER.filter((k) => a.machines[k]).map((k) => (
                    <span key={k} className={`rounded border px-1.5 py-0.5 text-[10px] ${TONE[k]}`}>
                      {kindText(k)} {number.format(a.machines[k] ?? 0)}{' '}
                      {t('roan.terminals', 'terminals')}
                    </span>
                  ))}
                </div>
              ) : null}
              {a.recoveries.length > 0 ? (
                <div className="text-[10px] leading-snug text-amber-700 dark:text-amber-400">
                  {a.recoveries.join(' · ')}
                </div>
              ) : null}
            </div>
          )
        })}
      </div>
    </div>
  )
}

/** 单台机器卡片里的执行器状态；三种执行器固定顺序，保持卡片对齐。 */
export function RoanExecutorBadges({ worker }: { worker: RoanWorker }): React.JSX.Element {
  const number = uiNumberFormat()
  return (
    <div className="space-y-1" data-testid="roan-executor-badges">
      {POOL_ADAPTERS.map((adapter) => {
        const st = executorState(worker, adapter)
        return (
          <div key={adapter} className="flex min-w-0 items-center gap-2 text-[11px]">
            <span className="w-14 shrink-0 text-muted-foreground">{adapterLabel(adapter)}</span>
            <span
              className={`shrink-0 rounded border px-1.5 py-0.5 text-[10px] ${TONE[st.kind]}`}
              title={st.recovery ?? undefined}
            >
              {st.kind === 'quota' || st.kind === 'auth' || st.kind === 'unknown'
                ? kindText(st.kind)
                : st.label}
            </span>
            <span
              className="min-w-0 flex-1 break-words text-muted-foreground"
              title={st.recovery ?? undefined}
            >
              {st.kind === 'quota'
                ? st.recovery
                : st.kind === 'absent'
                  ? ''
                  : `${number.format(st.free)}/${number.format(st.total)}`}
            </span>
          </div>
        )
      })}
    </div>
  )
}
