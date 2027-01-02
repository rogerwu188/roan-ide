import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import { memberQuotaWait } from './server-text'
import { statusLabel as roanStatusLabel, taskOrigin } from './task-labels'
import {
  DndContext,
  MouseSensor,
  TouchSensor,
  useSensor,
  useSensors,
  closestCenter
} from '@dnd-kit/core'
import {
  SortableContext,
  useSortable,
  verticalListSortingStrategy,
  arrayMove
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import React, { useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import type { RoanTask, RoanTaskDetail, RoanTaskEvent } from '../../../../shared/roan/types'
import { formatRoanTime } from '../../../../shared/roan/utc-time'
import { useUtcDay } from './run-clock'
import { RunListTiming } from './RoanRunStatus'
import { finishingLabel, machineLabel } from './task-progress'
import { roanUi } from './roan-ui-state'
import { mergeLabel } from './task-merge'

export const TASK_LIST_LIMIT = 50

export { statusLabel as roanStatusLabel } from './task-labels'
export function roanStatusTone(status?: string | null): string {
  switch (status) {
    case 'succeeded':
      return 'bg-status-success/15 text-status-success'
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

const FILTERS = ['queued', 'running', 'succeeded', 'failed', 'cancelled']

function TaskRow({
  id,
  project,
  children,
  ...props
}: React.ComponentProps<'button'> & { id: string; project?: string }) {
  const t = useTranslate()
  const { setNodeRef, listeners, transform, transition, isDragging } = useSortable({ id })
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          {...props}
          {...listeners}
          ref={setNodeRef}
          style={{
            transform: CSS.Translate.toString(transform && { ...transform, x: 0 }),
            transition,
            position: 'relative',
            zIndex: isDragging ? 1 : undefined
          }}
        >
          {children}
        </button>
      </TooltipTrigger>
      {!isDragging && project && (
        <TooltipContent side="right" className="max-w-xs break-words">
          {t('roan.project', 'Project')} · {project}
        </TooltipContent>
      )}
    </Tooltip>
  )
}

function loadOrder(key?: string): string[] {
  try {
    const saved: unknown = key && JSON.parse(localStorage.getItem(key) ?? '[]')
    return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string') : []
  } catch {
    return []
  }
}

export function RoanTaskList({
  orderKey,
  myName,
  history = false,
  tasks,
  selectedId,
  detail,
  taskEvents,
  forbidden,
  error,
  loading,
  onRefresh
}: {
  orderKey?: string
  myName: string
  history?: boolean
  tasks: RoanTask[] | undefined
  selectedId: string | null
  detail?: RoanTaskDetail | null
  taskEvents?: RoanTaskEvent[]
  forbidden?: boolean
  error: string | null
  loading: boolean
  onRefresh: () => void
}): React.JSX.Element {
  const t = useTranslate()
  const locale = useIntlLocale()
  const number = uiNumberFormat(undefined, locale)
  const today = useUtcDay()

  const [filter, setFilter] = useState('all')
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 200, tolerance: 6 } })
  )
  const [saved, setSaved] = useState(() => ({ key: orderKey, ids: loadOrder(orderKey) }))
  if (saved.key !== orderKey) {
    setSaved({ key: orderKey, ids: loadOrder(orderKey) })
  }
  const positions = new Map((saved.key === orderKey ? saved.ids : []).map((id, i) => [id, i]))
  const ordered = [...(tasks ?? [])].sort(
    (a, b) => (positions.get(a.id) ?? -1) - (positions.get(b.id) ?? -1)
  )
  const visible = ordered.filter(
    ({ status }) =>
      filter === 'all' || status === filter || (filter === 'running' && status === 'leased')
  )
  const outsideList = selectedId && tasks && !visible.some((task) => task.id === selectedId)

  return (
    <>
      <div className="space-y-1 border-b border-border px-3 py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <div className="mr-auto text-xs font-semibold text-foreground">
            {history ? t('roan.history', 'History') : t('roan.taskList', 'Task list')}
          </div>
          <Select value={filter} onValueChange={setFilter}>
            <SelectTrigger
              size="xs"
              aria-label={t('roan.taskStatus', 'Task status')}
              data-testid="roan-task-status-select"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent position="popper">
              <SelectItem value="all">{t('roan.allStatuses', 'All statuses')}</SelectItem>
              {FILTERS.map((status) => (
                <SelectItem key={status} value={status}>
                  {roanStatusLabel(status, t)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button type="button" size="xs" variant="ghost" disabled={loading} onClick={onRefresh}>
            {loading ? t('roan.refreshing', 'Refreshing…') : t('roan.refresh', 'Refresh')}
          </Button>
        </div>
        <div className="flex items-end justify-between gap-2 text-[11px] text-muted-foreground">
          <span>
            {t('roan.filteringTheLatest', 'Filtering the latest')} {number.format(TASK_LIST_LIMIT)}{' '}
            {t('roan.tasks', 'tasks')}
            {tasks
              ? t('roan.showing', ' · Showing {{value0}}/{{value1}}', {
                  value0: number.format(visible.length),
                  value1: number.format(tasks.length)
                })
              : null}
          </span>
          <span>UTC</span>
        </div>
        {outsideList ? (
          <div className="text-[11px] text-muted-foreground">
            {t('roan.theTaskOnTheRightIsntInThis', 'The task on the right isn’t in this list.')}
          </div>
        ) : null}
      </div>
      {error ? <div className="px-3 py-2 text-xs text-destructive">{error}</div> : null}
      <div className="scrollbar-sleek min-h-0 flex-1 overflow-auto" data-testid="roan-task-list">
        {visible.length === 0 && !error ? (
          <div className="px-3 py-8 text-center text-xs text-muted-foreground">
            {!tasks ? (
              t('roan.loadingTasks', 'Loading tasks…')
            ) : tasks.length === 0 ? (
              history ? (
                t(
                  'roan.noConversationsYetSendYourFirstMessageOn',
                  'No conversations yet. Send your first message on the right.'
                )
              ) : (
                t('roan.noTasksYet', 'No tasks yet.')
              )
            ) : (
              <>
                {t('roan.noTasksWithThisStatus', 'No tasks with this status.')}
                <Button type="button" size="xs" variant="ghost" onClick={() => setFilter('all')}>
                  {t('roan.showAllStatuses', 'Show all statuses')}
                </Button>
              </>
            )}
          </div>
        ) : null}
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          onDragEnd={({ active, over }) => {
            if (!over || over.id === active.id) {
              return
            }
            const ids = visible.map((task) => task.id)
            const from = ids.indexOf(String(active.id)),
              to = ids.indexOf(String(over.id))
            if (from === -1 || to === -1) {
              return
            }
            const moved = arrayMove(ids, from, to)
            const included = new Set(ids)
            let index = 0
            const next = ordered.map((task) => (included.has(task.id) ? moved[index++] : task.id))
            setSaved({ key: orderKey, ids: next })
            try {
              if (orderKey) {
                localStorage.setItem(orderKey, JSON.stringify(next))
              }
            } catch {
              /* Session only. */
            }
          }}
        >
          <SortableContext
            items={visible.map((task) => task.id)}
            strategy={verticalListSortingStrategy}
          >
            {visible.map((task) => {
              const current = detail?.id === task.id ? detail : task
              const finishing = finishingLabel(current.finishing, t)
              const merge = mergeLabel(current.merge, t)
              return (
                <TaskRow
                  project={task.display_name || task.project || undefined}
                  id={task.id}
                  key={task.id}
                  type="button"
                  onClick={() => roanUi.selectTask(task.id)}
                  className={`flex w-full flex-col gap-1 border-b border-border/60 px-3 py-2 text-left transition-colors hover:bg-accent ${
                    selectedId === task.id ? 'bg-accent' : ''
                  }`}
                >
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    {!finishing && (
                      <span
                        className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${roanStatusTone(current.status)}`}
                      >
                        {memberQuotaWait(current, t) || roanStatusLabel(current.status, t)}
                      </span>
                    )}
                    <span className="min-w-0 flex-1 [overflow-wrap:anywhere] text-xs font-medium text-foreground">
                      {history && typeof task.conversationTitle === 'string'
                        ? task.conversationTitle
                        : task.title || task.prompt || t('roan.runUntitled', 'Untitled task')}
                    </span>
                  </div>
                  {history &&
                    task.continued_from &&
                    typeof task.conversationTitle === 'string' &&
                    task.conversationTitle !==
                      (task.title || task.prompt || t('roan.runUntitled', 'Untitled task')) && (
                      <span className="w-full [overflow-wrap:anywhere] text-xs text-muted-foreground">
                        {task.title || task.prompt || t('roan.runUntitled', 'Untitled task')}
                      </span>
                    )}
                  <div className="text-[11px] text-muted-foreground [overflow-wrap:anywhere]">
                    {taskOrigin(task, myName, t)}
                  </div>
                  <div className="flex min-w-0 flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                    <span className="truncate">{task.display_name || task.project || '—'}</span>
                    <span className="truncate">
                      {history && task.continued_from
                        ? typeof task.visibleTurns === 'number'
                          ? t('roan.turns', 'Turns · {{value0}}', { value0: task.visibleTurns })
                          : t('roan.continue', 'Continue')
                        : machineLabel(task.worker_label)}
                    </span>
                    <span className="ml-auto shrink-0 tabular-nums">
                      {formatRoanTime(task.created_at, today, 'list')}
                    </span>
                  </div>
                  {finishing ? (
                    <span className="text-xs font-medium text-primary tabular-nums">
                      {finishing}
                    </span>
                  ) : forbidden && task.id === selectedId ? null : (
                    <RunListTiming
                      task={current}
                      events={detail?.id === task.id ? taskEvents : undefined}
                    />
                  )}
                  {merge && (
                    <span className="w-full [overflow-wrap:anywhere] text-[11px] text-muted-foreground">
                      {merge}
                    </span>
                  )}
                </TaskRow>
              )
            })}
          </SortableContext>
        </DndContext>
      </div>
    </>
  )
}
