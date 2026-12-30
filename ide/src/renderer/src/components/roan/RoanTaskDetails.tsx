import { receiptLabel, statusLabel } from './task-labels'
import { machineLabel } from './task-progress'
import { ADAPTER_LABELS } from './roan-pool-view'
import { reasonText, taskFailure } from './task-history'
import { serverText } from './server-text'
import { useTranslate } from '@/i18n/use-translate'
import { formatRoanTime } from '../../../../shared/roan/utc-time'
import { useUtcDay } from './run-clock'
import React from 'react'
import { Button } from '@/components/ui/button'
import type { taskResultBranch } from '../../../../shared/roan/task-repository'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { RoanTaskInsight } from './RoanTaskInsight'
import { RoanTaskProcess, useProcess } from './RoanTaskProcess'
import type { TaskFeed } from './use-task-events'
import { taskModelText, requestedModelText } from '../../../../shared/roan/task-model'

export function RoanTaskDetails({
  detail,
  branch,
  feed
}: {
  detail: RoanTaskDetail
  branch: ReturnType<typeof taskResultBranch>
  feed?: TaskFeed
}): React.JSX.Element {
  const t = useTranslate()
  const today = useUtcDay()

  const error = taskFailure(detail, t)
  const answer =
    (typeof detail.result === 'string' ? detail.result : serverText(detail.result, 'final_text')) ||
    serverText(detail, 'final_text')
  const process = useProcess(detail, feed, answer)
  const branchUrl = branch?.url
  const requestedModel = requestedModelText(detail)
  return (
    <>
      <section className="grid grid-cols-2 gap-x-6 gap-y-1 text-xs sm:grid-cols-3">
        <Meta
          label={t('roan.project', 'Project')}
          value={detail.display_name || detail.project || '—'}
        />
        <Meta
          label={t('roan.terminal', 'Terminal')}
          value={
            machineLabel(detail.worker_label) || t('roan.awaitingAssignment', 'Awaiting assignment')
          }
        />
        <Meta
          label={t('roan.adapter', 'Adapter')}
          value={ADAPTER_LABELS[detail.adapter ?? ''] || '—'}
        />
        {requestedModel ? (
          <Meta label={taskModelText(t).requestedModel} value={requestedModel} />
        ) : null}
        <Meta
          label={t('roan.created', 'Created')}
          value={formatRoanTime(detail.created_at, today)}
        />
        <Meta
          label={t('roan.started416', 'Started')}
          value={formatRoanTime(detail.started_at, today)}
        />
        {detail.finished_at && (
          <Meta
            label={t('roan.finished417', 'Finished')}
            value={formatRoanTime(detail.finished_at, today)}
          />
        )}
        {error && <Meta label={t('roan.errorMessage', 'Error message')} value={error} />}
      </section>

      {branch ? (
        <section
          className="flex items-center gap-2 rounded-md border border-border px-3 py-2 text-xs"
          data-testid="roan-result-branch"
        >
          <span className="shrink-0 text-muted-foreground">
            {t('roan.resultBranch', 'Result branch')}
          </span>
          <code className="min-w-0 flex-1 break-all">{branch.name}</code>
          {branchUrl ? (
            <Button
              type="button"
              size="xs"
              variant="outline"
              title={branchUrl}
              onClick={() => void window.api.roan.openExternal(branchUrl)}
            >
              {t('roan.openInBrowser', 'Open in browser')}
            </Button>
          ) : branch.unpublished ? (
            <span className="shrink-0 text-muted-foreground">
              {t('roan.notPushed', 'Not pushed')}
            </span>
          ) : null}
        </section>
      ) : null}

      {feed && detail.prompt ? (
        <section>
          <SectionTitle>{t('roan.taskDescription', 'Task description')}</SectionTitle>
          <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2.5 text-xs text-foreground">
            {detail.prompt}
          </pre>
        </section>
      ) : null}

      {feed && <RoanTaskProcess process={process} feed={feed} />}

      {feed && answer ? (
        <section>
          <SectionTitle>{t('roan.result', 'Result')}</SectionTitle>
          <pre className="mt-1 max-h-56 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2.5 font-mono text-[11px] text-foreground">
            {answer}
          </pre>
        </section>
      ) : null}

      <div className={feed ? 'space-y-4' : 'grid items-start gap-3 @lg:grid-cols-2'}>
        <RoanTaskInsight detail={detail} />

        <section>
          <SectionTitle>{t('roan.receipts', 'Receipts')}</SectionTitle>
          {detail.receipts && detail.receipts.length > 0 ? (
            <ul className="mt-1 space-y-1">
              {detail.receipts.map((r) => (
                <li key={r.seq} className="flex flex-wrap gap-2 text-[11px] text-muted-foreground">
                  <span className="shrink-0 font-mono">{formatRoanTime(r.ts, today)}</span>
                  <span className="shrink-0 font-medium text-foreground">
                    {receiptLabel(r.type, t) || t('roan.update', 'Update')}
                  </span>
                  <span className="min-w-0 break-all">
                    {typeof (r as Record<string, unknown>).status === 'string'
                      ? statusLabel(serverText(r, 'status'), t)
                      : ''}{' '}
                    {typeof (r as Record<string, unknown>).error_code === 'string'
                      ? reasonText(serverText(r, 'error_code'), t)
                      : ''}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <div className="mt-1 text-[11px] text-muted-foreground">
              {t('roan.noReceiptsYet', 'No receipts yet')}
            </div>
          )}
        </section>
      </div>
    </>
  )
}

function SectionTitle({ children }: { children: React.ReactNode }): React.JSX.Element {
  return (
    <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
      {children}
    </h3>
  )
}

function Meta({ label, value }: { label: string; value: string }): React.JSX.Element {
  return (
    <div className="min-w-0">
      <span className="text-muted-foreground">{label} · </span>
      <span className="break-all text-foreground">{value}</span>
    </div>
  )
}
