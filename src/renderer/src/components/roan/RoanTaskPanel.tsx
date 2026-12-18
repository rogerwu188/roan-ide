import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import type {
  RoanReceiptEvent,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent
} from '../../../../shared/roan/types'
import { RoanProjectPicker } from './RoanProjectSelect'
import { useRoanProjects } from './roan-project-state'
import { roanUi, useRoanUi } from './roan-ui-state'

const STATUS_LABEL: Record<string, string> = {
  queued: '排队中',
  leased: '已领取',
  running: '执行中',
  succeeded: '成功',
  failed: '失败',
  cancelled: '已取消'
}

export function roanStatusLabel(status?: string | null): string {
  if (!status) return '未知'
  return STATUS_LABEL[status] ?? status
}

export function roanStatusTone(status?: string | null): string {
  switch (status) {
    case 'succeeded':
      return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'
    case 'failed':
      return 'bg-destructive/15 text-destructive'
    case 'running':
    case 'leased':
      return 'bg-primary/15 text-primary'
    case 'cancelled':
      return 'bg-muted text-muted-foreground'
    default:
      return 'bg-amber-500/15 text-amber-700 dark:text-amber-400'
  }
}

function formatTime(value?: string | null): string {
  if (!value) return ''
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString()
}

export function findTaskBranch(detail: RoanTaskDetail | null | undefined): string | null {
  if (!detail) return null
  const receipts = detail.receipts ?? []
  for (let i = receipts.length - 1; i >= 0; i -= 1) {
    const r = receipts[i] as Record<string, unknown>
    if (typeof r.branch === 'string' && r.branch) {
      return r.branch
    }
  }
  const result = detail.result as Record<string, unknown> | null | undefined
  if (result && typeof result === 'object') {
    if (typeof result.branch === 'string' && result.branch) return result.branch
    const push = result.push as Record<string, unknown> | undefined
    if (push && typeof push.branch === 'string' && push.branch) return push.branch
  }
  return typeof detail.branch === 'string' && detail.branch ? detail.branch : null
}

export function RoanTaskPanel(): React.JSX.Element {
  const [tasks, setTasks] = useState<RoanTask[]>([])
  const [events, setEvents] = useState<RoanReceiptEvent[]>([])
  const [listError, setListError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<RoanTaskDetail | null>(null)
  const [taskEvents, setTaskEvents] = useState<RoanTaskEvent[]>([])
  const [detailError, setDetailError] = useState<string | null>(null)
  const [cancelBusy, setCancelBusy] = useState(false)
  const selectedRef = useRef<string | null>(null)
  selectedRef.current = selectedId
  const { current: project } = useRoanProjects()
  const ui = useRoanUi()

  const refreshList = useCallback(async () => {
    setLoading(true)
    try {
      const res = await window.api.roan.listTasks({ limit: 50, project: project || undefined })
      if (res.ok) {
        setTasks(res.tasks ?? [])
        setListError(null)
      } else {
        setListError(res.errorMsg || res.errorCode || '读取任务列表失败')
      }
      const ev = await window.api.roan.listEvents({ limit: 30 })
      if (ev.ok) {
        setEvents((ev.events ?? []).slice().reverse())
      }
    } catch (err) {
      setListError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [project])

  const refreshDetail = useCallback(async (taskId: string) => {
    try {
      const res = await window.api.roan.getTask(taskId)
      if (selectedRef.current !== taskId) return
      if (res.ok && res.task) {
        setDetail(res.task)
        setDetailError(null)
      } else {
        setDetailError(res.errorMsg || res.errorCode || '读取任务详情失败')
      }
      const ev = await window.api.roan.getTaskEvents(taskId)
      if (selectedRef.current === taskId && ev.ok) {
        setTaskEvents(ev.events ?? [])
      }
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  useEffect(() => {
    if (ui.selectedTaskId && ui.selectedTaskId !== selectedRef.current) {
      setSelectedId(ui.selectedTaskId)
    }
  }, [ui.selectedTaskId])

  useEffect(() => {
    void refreshList()
    const timer = window.setInterval(() => {
      void refreshList()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [refreshList, ui.selectedTaskId])

  useEffect(() => {
    if (!selectedId) {
      setDetail(null)
      setTaskEvents([])
      return
    }
    void refreshDetail(selectedId)
    const timer = window.setInterval(() => {
      void refreshDetail(selectedId)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [selectedId, refreshDetail])

  const branch = useMemo(() => findTaskBranch(detail), [detail])
  const active = detail && !['succeeded', 'failed', 'cancelled'].includes(detail.status)

  const cancelTask = useCallback(async () => {
    if (!selectedId || cancelBusy) return
    setCancelBusy(true)
    try {
      const res = await window.api.roan.cancelTask(selectedId)
      if (res.ok) {
        toast.success('已请求取消任务')
        void refreshDetail(selectedId)
        void refreshList()
      } else {
        toast.error(res.errorMsg || res.errorCode || '取消失败')
      }
    } finally {
      setCancelBusy(false)
    }
  }, [selectedId, cancelBusy, refreshDetail, refreshList])

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[minmax(280px,360px)_minmax(0,1fr)] gap-4 overflow-hidden">
      <div className="flex min-h-0 flex-col rounded-lg border border-border">
        <div className="border-b border-border px-3 py-2" data-testid="roan-task-project-bar">
          <RoanProjectPicker
            id="roan-task-project"
            allowAll
            showLabel={false}
            testId="roan-task-project-select"
          />
        </div>
        <div className="flex items-center justify-between border-b border-border px-3 py-2">
          <div className="text-xs font-semibold text-foreground">
            任务列表 <span className="text-muted-foreground">({tasks.length})</span>
          </div>
          <Button type="button" size="xs" variant="ghost" disabled={loading} onClick={() => void refreshList()}>
            {loading ? '刷新中…' : '刷新'}
          </Button>
        </div>
        {listError ? <div className="px-3 py-2 text-xs text-destructive">{listError}</div> : null}
        <div className="min-h-0 flex-1 overflow-auto">
          {tasks.length === 0 && !listError ? (
            <div className="px-3 py-8 text-center text-xs text-muted-foreground">
              还没有任务。点击「新建任务」派一单到算力池。
            </div>
          ) : null}
          {tasks.map((task) => (
            <button
              key={task.id}
              type="button"
              onClick={() => {
                roanUi.selectTask(task.id)
                setSelectedId(task.id)
              }}
              className={`flex w-full flex-col gap-1 border-b border-border/60 px-3 py-2 text-left transition-colors hover:bg-accent ${
                selectedId === task.id ? 'bg-accent' : ''
              }`}
            >
              <div className="flex items-center gap-2">
                <span
                  className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${roanStatusTone(task.status)}`}
                >
                  {roanStatusLabel(task.status)}
                </span>
                <span className="min-w-0 flex-1 truncate text-xs font-medium text-foreground">
                  {task.title || task.prompt || task.id}
                </span>
              </div>
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                <span className="truncate">{task.display_name || task.project || '—'}</span>
                <span className="truncate">{task.worker_label || task.worker_id || ''}</span>
                <span className="ml-auto shrink-0">{formatTime(task.created_at)}</span>
              </div>
            </button>
          ))}
        </div>
        <div className="max-h-40 overflow-auto border-t border-border px-3 py-2">
          <div className="mb-1 text-[11px] font-semibold text-muted-foreground">最新回执</div>
          {events.length === 0 ? (
            <div className="text-[11px] text-muted-foreground">暂无回执</div>
          ) : (
            <ul className="space-y-1">
              {events.slice(0, 8).map((ev) => (
                <li key={ev.seq} className="truncate text-[11px] text-muted-foreground">
                  <span className="mr-1 text-foreground">{ev.type}</span>
                  {ev.title || ev.task_id}
                  <span className="ml-1">{formatTime(ev.ts)}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="flex min-h-0 flex-col overflow-hidden rounded-lg border border-border">
        {!selectedId ? (
          <div className="flex flex-1 items-center justify-center text-xs text-muted-foreground">
            选择左侧任务查看进度、回执与结果
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="flex items-center gap-2 border-b border-border px-4 py-2.5">
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-semibold text-foreground">
                  {detail?.title || detail?.prompt || selectedId}
                </div>
                <div className="truncate font-mono text-[11px] text-muted-foreground">{selectedId}</div>
              </div>
              {detail ? (
                <span
                  className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${roanStatusTone(detail.status)}`}
                >
                  {roanStatusLabel(detail.status)}
                </span>
              ) : null}
              {branch ? (
                <Button
                  type="button"
                  size="xs"
                  variant="outline"
                  onClick={() => roanUi.openDiff({ taskId: selectedId, ref: branch, label: branch })}
                >
                  查看 Diff
                </Button>
              ) : null}
              <Button
                type="button"
                size="xs"
                variant="outline"
                onClick={() =>
                  roanUi.openNewTask({
                    continueFrom: selectedId,
                    prompt: detail?.prompt ? `继续：${detail.prompt}` : ''
                  })
                }
              >
                继续编辑
              </Button>
              {active ? (
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  disabled={cancelBusy}
                  onClick={() => void cancelTask()}
                >
                  取消
                </Button>
              ) : null}
            </div>
            {detailError ? <div className="px-4 py-2 text-xs text-destructive">{detailError}</div> : null}
            <div className="min-h-0 flex-1 space-y-4 overflow-auto px-4 py-3">
              {detail ? (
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
                            <span>{typeof ev.ts === 'number' ? formatTime(new Date(ev.ts).toISOString()) : formatTime(ev.ts as string | undefined)}</span>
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
              ) : (
                <div className="text-xs text-muted-foreground">加载中…</div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}

function SectionTitle({ children }: { children: React.ReactNode }): React.JSX.Element {
  return <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">{children}</h3>
}

function Meta({ label, value }: { label: string; value: string }): React.JSX.Element {
  return (
    <div className="min-w-0">
      <span className="text-muted-foreground">{label}：</span>
      <span className="break-all text-foreground">{value}</span>
    </div>
  )
}
