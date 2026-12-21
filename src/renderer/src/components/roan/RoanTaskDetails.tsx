import React from 'react'
import { Button } from '@/components/ui/button'
import type { taskResultBranch } from '../../../../shared/roan/task-repository'
import type { RoanTaskDetail, RoanTaskEvent } from '../../../../shared/roan/types'
import { RoanTaskInsight } from './RoanTaskInsight'

export function formatTime(value?: string | null): string {
  if (!value) {
    return ''
  }
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) {
    return value
  }
  return d.toLocaleString()
}

export function RoanTaskDetails({
  detail,
  branch,
  taskEvents
}: {
  detail: RoanTaskDetail
  branch: ReturnType<typeof taskResultBranch>
  taskEvents: RoanTaskEvent[]
}): React.JSX.Element {
  const branchUrl = branch?.url
  return (
    <>
      <section className="grid grid-cols-2 gap-x-6 gap-y-1 text-xs sm:grid-cols-3">
        <Meta label="项目" value={detail.display_name || detail.project || '—'} />
        <Meta label="执行机器" value={detail.worker_label || detail.worker_id || '待分配'} />
        <Meta label="适配器" value={detail.adapter || '—'} />
        <Meta label="创建时间" value={formatTime(detail.created_at)} />
        <Meta label="开始时间" value={formatTime(detail.started_at)} />
        <Meta label="结束时间" value={formatTime(detail.finished_at)} />
        {detail.error_code ? <Meta label="错误码" value={detail.error_code} /> : null}
        {detail.error_msg ? <Meta label="错误信息" value={detail.error_msg} /> : null}
      </section>

      {branch ? (
        <section
          className="flex items-center gap-2 rounded-md border border-border px-3 py-2 text-xs"
          data-testid="roan-result-branch"
        >
          <span className="shrink-0 text-muted-foreground">结果分支</span>
          <code className="min-w-0 flex-1 break-all">{branch.name}</code>
          {branchUrl ? (
            <Button
              type="button"
              size="xs"
              variant="outline"
              title={branchUrl}
              onClick={() => void window.api.roan.openExternal(branchUrl)}
            >
              在浏览器打开
            </Button>
          ) : branch.unpublished ? (
            <span className="shrink-0 text-muted-foreground">未推送</span>
          ) : null}
        </section>
      ) : null}

      {detail.prompt ? (
        <section>
          <SectionTitle>任务说明</SectionTitle>
          <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2.5 text-xs text-foreground">
            {detail.prompt}
          </pre>
        </section>
      ) : null}

      {detail.result ? (
        <section>
          <SectionTitle>结果</SectionTitle>
          <pre className="mt-1 max-h-56 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2.5 font-mono text-[11px] text-foreground">
            {typeof detail.result === 'string'
              ? detail.result
              : JSON.stringify(detail.result, null, 2)}
          </pre>
        </section>
      ) : null}

      <RoanTaskInsight detail={detail} />

      <section>
        <SectionTitle>回执</SectionTitle>
        {detail.receipts && detail.receipts.length > 0 ? (
          <ul className="mt-1 space-y-1">
            {detail.receipts.map((r) => (
              <li key={r.seq} className="flex gap-2 text-[11px] text-muted-foreground">
                <span className="shrink-0 font-mono">{formatTime(r.ts)}</span>
                <span className="shrink-0 font-medium text-foreground">{r.type}</span>
                <span className="min-w-0 break-all">
                  {typeof (r as Record<string, unknown>).status === 'string'
                    ? String((r as Record<string, unknown>).status)
                    : ''}{' '}
                  {typeof (r as Record<string, unknown>).error_code === 'string'
                    ? String((r as Record<string, unknown>).error_code)
                    : ''}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <div className="mt-1 text-[11px] text-muted-foreground">暂无回执</div>
        )}
      </section>

      <section>
        <SectionTitle>事件</SectionTitle>
        {taskEvents.length > 0 ? (
          <ul className="mt-1 space-y-1">
            {taskEvents.map((ev, idx) => (
              <li key={String(ev.id ?? idx)} className="text-[11px] text-muted-foreground">
                <span className="mr-1 font-medium text-foreground">{ev.kind || 'event'}</span>
                <span>
                  {typeof ev.ts === 'number'
                    ? formatTime(new Date(ev.ts).toISOString())
                    : formatTime(ev.ts as string | undefined)}
                </span>
                <span className="ml-2 break-all">
                  {typeof ev.payload === 'string'
                    ? ev.payload.slice(0, 300)
                    : ev.payload
                      ? JSON.stringify(ev.payload).slice(0, 300)
                      : ''}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <div className="mt-1 text-[11px] text-muted-foreground">暂无事件</div>
        )}
      </section>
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
      <span className="text-muted-foreground">{label}：</span>
      <span className="break-all text-foreground">{value}</span>
    </div>
  )
}
