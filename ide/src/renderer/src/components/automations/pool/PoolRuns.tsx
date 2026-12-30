import { useEffect, useState } from 'react'
import { ArrowUpRight, CheckCircle2, CircleDashed, CircleX, SkipForward } from 'lucide-react'
import { selectRoanProject } from '@/components/roan/roan-project-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { useTranslate } from '@/i18n/use-translate'
import type {
  AutomationData,
  PoolAutomation,
  PoolRun
} from '../../../../../shared/roan/automations'
import { poolRequest } from './pool-client'
import { reason, requestError, runLabel, utcTime } from './pool-copy'

const pageSize = 10

export function RunResult({ run }: { run: PoolRun }) {
  const t = useTranslate()
  const state = run.task_status || run.status
  const Icon =
    state === 'succeeded'
      ? CheckCircle2
      : state === 'failed'
        ? CircleX
        : state === 'skipped'
          ? SkipForward
          : CircleDashed
  const tone =
    state === 'succeeded'
      ? 'text-status-success'
      : state === 'failed'
        ? 'text-destructive'
        : 'text-muted-foreground'
  return (
    <span className={`inline-flex items-center gap-1.5 text-xs font-medium ${tone}`}>
      <Icon className="size-3.5 shrink-0" />
      {runLabel(run, t)}
    </span>
  )
}

export function PoolRuns({
  plan,
  close,
  signIn
}: {
  plan: PoolAutomation
  close: () => void
  signIn: () => void
}) {
  const t = useTranslate()
  const [offset, setOffset] = useState(0)
  const [retry, setRetry] = useState(0)
  const [page, setPage] = useState<AutomationData<'runs'>>()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    setPage(undefined)
    setError('')
    void poolRequest({ action: 'runs', id: plan.id, limit: pageSize, offset }).then((res) => {
      if (!active) {
        return
      }
      if (res.status === 401) {
        signIn()
        return
      }
      if (res.ok && Array.isArray(res.data?.runs)) {
        setPage(res.data)
      } else {
        setError(requestError(res, t))
      }
    })
    return () => {
      active = false
    }
  }, [plan.id, offset, retry, signIn, t])

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) {
          close()
        }
      }}
    >
      <DialogContent size="list" className="sm:max-w-2xl" showCloseButton scrollable>
        <DialogHeader>
          <DialogTitle>{t('poolAutomation.history', 'Run history')}</DialogTitle>
          <DialogDescription className="break-words">{plan.name} · UTC</DialogDescription>
        </DialogHeader>
        {error ? (
          <div role="alert" className="text-sm text-destructive">
            {error}
            <Button variant="link" onClick={() => setRetry((v) => v + 1)}>
              {t('roan.retry', 'Retry')}
            </Button>
          </div>
        ) : !page || !page.runs.length ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            {!page ? t('roan.loading', 'Loading…') : t('poolAutomation.none', 'No runs yet')}
          </p>
        ) : (
          <div className="scrollbar-sleek max-h-[55vh] divide-y divide-border overflow-y-auto border-y border-border">
            {page.runs.map((run, index) => {
              const detail = reason(run.reason, run.reason_text, t) || run.task_error_code
              const openLabel = t('poolAutomation.open', 'Open conversation')
              return (
                <button
                  key={offset + index}
                  type="button"
                  disabled={!run.task_id}
                  title={run.task_id ? openLabel : undefined}
                  className="flex w-full items-center gap-3 rounded-sm px-2 py-3 text-left text-sm outline-none enabled:cursor-pointer enabled:hover:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                  onClick={() => {
                    if (!run.task_id) {
                      return
                    }
                    close()
                    selectRoanProject(run.project)
                    roanUi.selectTask(run.task_id)
                    roanUi.openPanel('tasks')
                  }}
                >
                  <span className="grid min-w-0 flex-1 gap-1">
                    <span className="flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums">
                      {utcTime(run.triggered_at)}
                      <span className="text-xs text-muted-foreground">
                        {run.trigger === 'manual'
                          ? t('poolAutomation.manual', 'Manual')
                          : t('poolAutomation.scheduled', 'Scheduled')}
                      </span>
                    </span>
                    <span className="truncate text-xs text-muted-foreground">
                      {run.project}
                      {run.task_id && ` · ${run.task_id}`}
                    </span>
                    {detail && (
                      <span className="break-words text-xs text-muted-foreground">{detail}</span>
                    )}
                  </span>
                  <RunResult run={run} />
                  {run.task_id ? (
                    <ArrowUpRight aria-label={openLabel} className="size-4 text-muted-foreground" />
                  ) : (
                    <span className="size-4" />
                  )}
                </button>
              )
            })}
          </div>
        )}
        {(offset > 0 || page?.has_more) && (
          <DialogFooter
            start={
              <span className="text-xs tabular-nums text-muted-foreground">
                {t('poolAutomation.page', 'Page {{page}}', { page: offset / pageSize + 1 })}
              </span>
            }
          >
            <Button
              size="sm"
              variant="outline"
              disabled={!offset}
              onClick={() => setOffset(offset - pageSize)}
            >
              {t('poolAutomation.previous', 'Previous')}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={!page?.has_more}
              onClick={() => setOffset(offset + pageSize)}
            >
              {t('poolAutomation.next', 'Next')}
            </Button>
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  )
}
