import { useEffect, useState } from 'react'
import { History, Pencil, Play, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import {
  projectOptionLabel,
  projectOptionValue,
  useRoanProjects
} from '@/components/roan/roan-project-state'
import type { PoolAutomation, PoolRun } from '../../../../../shared/roan/automations'
import { getAutomationTemplates, type AutomationTemplate } from '../authoring/automation-templates'
import { poolRequest } from './pool-client'
import { reason, scheduleText, utcTime } from './pool-copy'
import { RunResult } from './PoolRuns'

type LastRun = PoolRun | null | 'unavailable'

function useLatestRuns(plans: PoolAutomation[], signIn: () => void) {
  const [latest, setLatest] = useState<Record<string, LastRun>>({})
  useEffect(() => {
    let active = true
    const queue = plans.values()
    async function load() {
      for (const plan of queue) {
        if (!active) {
          return
        }
        const res = await poolRequest({ action: 'runs', id: plan.id, limit: 1, offset: 0 })
        if (!active) {
          return
        }
        if (res.status === 401) {
          active = false
          signIn()
          return
        }
        const last =
          res.ok && Array.isArray(res.data?.runs) ? (res.data.runs[0] ?? null) : 'unavailable'
        setLatest((prev) => ({ ...prev, [plan.id]: last }))
      }
    }
    // The list endpoint has no run summaries. Bound requests even for site admins.
    for (let i = 0; i < Math.min(plans.length, 4); i++) {
      void load()
    }
    return () => {
      active = false
    }
  }, [plans, signIn])
  return latest
}

export type RowAction = 'edit' | 'history' | 'run' | 'pause' | 'resume' | 'delete'

const grid =
  'grid gap-x-4 gap-y-2 @min-[66rem]/rail-page:grid-cols-[minmax(10rem,2fr)_minmax(6rem,1fr)_minmax(8rem,1.3fr)_9rem_7rem_6rem_10rem] @min-[66rem]/rail-page:items-center'
const compactLabel = 'mr-2 text-xs text-muted-foreground @min-[66rem]/rail-page:hidden'

export function PoolList({
  plans,
  busy,
  action,
  create,
  signIn
}: {
  plans: PoolAutomation[]
  busy: boolean
  action: (action: RowAction, plan: PoolAutomation) => void
  create: (template: AutomationTemplate) => void
  signIn: () => void
}) {
  const t = useTranslate()
  const locale = useIntlLocale()
  const { projects } = useRoanProjects()
  const latest = useLatestRuns(plans, signIn)
  const schedule = t('poolAutomation.schedule', 'Schedule (UTC)')
  const next = t('poolAutomation.nextRun', 'Next run (UTC)')
  const last = t('poolAutomation.last', 'Last result')
  const project = t('roan.project', 'Project')
  const history = t('poolAutomation.history', 'Run history')
  const run = t('poolAutomation.run', 'Run now')
  const edit = t('poolAutomation.edit', 'Edit')
  const remove = t('roan.delete', 'Delete')
  return (
    <>
      {plans.length > 0 ? (
        <section className="text-sm">
          <div
            className={`${
              grid
            } sticky top-0 z-10 border-b border-border bg-background py-3 text-xs font-medium text-muted-foreground @max-[66rem]/rail-page:hidden`}
          >
            <span>{t('poolAutomation.name', 'Name')}</span>
            <span>{project}</span>
            <span>{schedule}</span>
            <span>{next}</span>
            <span>{last}</span>
            <span>{t('poolAutomation.status', 'Status')}</span>
          </div>
          {plans.map((plan) => {
            const option = projects.find((p) => projectOptionValue(p) === plan.project)
            const result = latest[plan.id]
            const toggle = plan.enabled
              ? t('poolAutomation.pause', 'Pause')
              : t('poolAutomation.resume', 'Resume')
            const pause = reason(plan.pause_reason, plan.pause_reason_text, t)
            return (
              <article
                key={plan.id}
                aria-label={plan.name}
                className={`${
                  grid
                } border-b border-border py-4 @max-[66rem]/rail-page:grid-cols-2 @max-[32rem]/rail-page:grid-cols-1`}
              >
                <div className="min-w-0 @max-[66rem]/rail-page:col-span-full">
                  <div className="break-words font-medium">{plan.name}</div>
                  {!plan.can_edit && (
                    <div className="mt-1 break-words text-xs text-muted-foreground">
                      {plan.owner_name} · {t('poolAutomation.readOnly', 'View only')}
                    </div>
                  )}
                  {pause && <div className="mt-1 text-xs text-destructive">{pause}</div>}
                </div>
                <span className="break-words text-muted-foreground" title={plan.project}>
                  <span className={compactLabel}>{project}</span>
                  {option ? projectOptionLabel(option) : plan.project}
                </span>
                <span className="break-words tabular-nums">
                  <span className={compactLabel}>{schedule}</span>
                  {scheduleText(plan.schedule, t, locale)}
                </span>
                <span className="tabular-nums">
                  <span className={compactLabel}>{next}</span>
                  {utcTime(plan.next_run_at)}
                </span>
                <span
                  className="flex items-center"
                  title={
                    result && result !== 'unavailable'
                      ? reason(result.reason, result.reason_text, t) ||
                        result.task_error_code ||
                        undefined
                      : undefined
                  }
                >
                  <span className={compactLabel}>{last}</span>
                  {result === 'unavailable' ? (
                    t('poolAutomation.unavailable', 'Unavailable')
                  ) : result ? (
                    <RunResult run={result} />
                  ) : result === null ? (
                    '—'
                  ) : (
                    '…'
                  )}
                </span>
                <div className="flex items-center gap-2 text-xs">
                  <Switch
                    size="compact"
                    checked={plan.enabled}
                    disabled={busy || !plan.can_edit}
                    title={toggle}
                    aria-label={toggle}
                    onCheckedChange={() => action(plan.enabled ? 'pause' : 'resume', plan)}
                  />
                  {plan.enabled
                    ? t('poolAutomation.enabled', 'Enabled')
                    : t('poolAutomation.paused', 'Paused')}
                </div>
                <div className="flex items-center gap-1 @min-[66rem]/rail-page:justify-end">
                  <Button
                    title={history}
                    aria-label={history}
                    size="icon-sm"
                    variant="ghost-muted"
                    disabled={busy}
                    onClick={() => action('history', plan)}
                  >
                    <History />
                  </Button>
                  {plan.can_edit && (
                    <>
                      <Button
                        title={run}
                        aria-label={run}
                        size="icon-sm"
                        variant="ghost-muted"
                        disabled={busy}
                        onClick={() => action('run', plan)}
                      >
                        <Play />
                      </Button>
                      <Button
                        title={edit}
                        aria-label={edit}
                        size="icon-sm"
                        variant="ghost-muted"
                        disabled={busy}
                        onClick={() => action('edit', plan)}
                      >
                        <Pencil />
                      </Button>
                      <Button
                        title={remove}
                        aria-label={remove}
                        size="icon-sm"
                        variant="ghost-muted-destructive"
                        disabled={busy}
                        onClick={() => action('delete', plan)}
                      >
                        <Trash2 />
                      </Button>
                    </>
                  )}
                </div>
              </article>
            )
          })}
        </section>
      ) : (
        <p className="py-8 text-center text-sm text-muted-foreground">
          {t('poolAutomation.empty', 'No compute pool automations yet.')}
        </p>
      )}
      <section className="py-7">
        <h2 className="mb-3 text-sm font-medium">
          {t('auto.components.automations.AutomationsPage.d207ab4c25', 'Start from a template')}
        </h2>
        <div className="grid gap-3 @min-[36rem]/rail-page:grid-cols-2 @min-[68rem]/rail-page:grid-cols-4">
          {getAutomationTemplates().map((template) => (
            <button
              type="button"
              key={template.id}
              disabled={busy}
              onClick={() => create(template)}
              className="grid cursor-pointer content-start gap-1.5 rounded-lg border border-border p-4 text-left hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
            >
              <span className="text-xs text-muted-foreground">{template.category}</span>
              <span className="text-sm font-medium">{template.label}</span>
              <span className="text-xs leading-relaxed text-muted-foreground">
                {template.description}
              </span>
            </button>
          ))}
        </div>
      </section>
    </>
  )
}
