import React, { useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import type { RoanTask } from '../../../../shared/roan/types'
import { formatTime } from './RoanTaskDetails'
import { roanUi } from './roan-ui-state'

export const TASK_LIST_LIMIT = 50

const STATUS_LABEL: Record<string, string> = {
  queued: '排队中',
  leased: '已领取',
  running: '执行中',
  succeeded: '成功',
  failed: '失败',
  cancelled: '已取消'
}

export function roanStatusLabel(status?: string | null): string {
  if (!status) {
    return '未知'
  }
  return STATUS_LABEL[status] ?? status
}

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

export function RoanTaskList({
  history = false,
  tasks,
  selectedId,
  error,
  loading,
  onRefresh
}: {
  history?: boolean
  tasks: RoanTask[] | undefined
  selectedId: string | null
  error: string | null
  loading: boolean
  onRefresh: () => void
}): React.JSX.Element {
  const [filter, setFilter] = useState('all')
  const visible = (tasks ?? []).filter(
    ({ status }) =>
      filter === 'all' || status === filter || (filter === 'running' && status === 'leased')
  )
  const outsideList = selectedId && tasks && !visible.some((task) => task.id === selectedId)

  return (
    <>
      <div className="space-y-1 border-b border-border px-3 py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <div className="mr-auto text-xs font-semibold text-foreground">{history ? '历史会话' : '任务列表'}</div>
          <Select value={filter} onValueChange={setFilter}>
            <SelectTrigger size="xs" aria-label="任务状态" data-testid="roan-task-status-select">
              <SelectValue />
            </SelectTrigger>
            <SelectContent position="popper">
              <SelectItem value="all">全部状态</SelectItem>
              {FILTERS.map((status) => (
                <SelectItem key={status} value={status}>
                  {roanStatusLabel(status)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button type="button" size="xs" variant="ghost" disabled={loading} onClick={onRefresh}>
            {loading ? '刷新中…' : '刷新'}
          </Button>
        </div>
        <div className="text-[11px] text-muted-foreground">
          仅筛选最近 {TASK_LIST_LIMIT} 条任务
          {tasks ? ` · 显示 ${visible.length}/${tasks.length} 条` : null}
        </div>
        {outsideList ? (
          <div className="text-[11px] text-muted-foreground">右侧任务不在当前列表中。</div>
        ) : null}
      </div>
      {error ? <div className="px-3 py-2 text-xs text-destructive">{error}</div> : null}
      <div className="scrollbar-sleek min-h-0 flex-1 overflow-auto" data-testid="roan-task-list">
        {visible.length === 0 && !error ? (
          <div className="px-3 py-8 text-center text-xs text-muted-foreground">
            {!tasks ? (
              '正在读取任务…'
            ) : tasks.length === 0 ? (
              history ? '还没有会话，在右侧发送第一条消息。' : '还没有任务。'
            ) : (
              <>
                没有符合当前状态的任务。
                <Button type="button" size="xs" variant="ghost" onClick={() => setFilter('all')}>
                  查看全部状态
                </Button>
              </>
            )}
          </div>
        ) : null}
        {visible.map((task) => (
          <button
            key={task.id}
            type="button"
            onClick={() => roanUi.selectTask(task.id)}
            className={`flex w-full flex-col gap-1 border-b border-border/60 px-3 py-2 text-left transition-colors hover:bg-accent ${
              selectedId === task.id ? 'bg-accent' : ''
            }`}
          >
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <span
                className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${roanStatusTone(task.status)}`}
              >
                {roanStatusLabel(task.status)}
              </span>
              <span className="min-w-0 flex-1 truncate text-xs font-medium text-foreground">
                {history && typeof task.conversationTitle === 'string'
                  ? task.conversationTitle : task.title || task.prompt || task.id}
              </span>
            </div>
            {history && task.continued_from && typeof task.conversationTitle === 'string' &&
              task.conversationTitle !== (task.title || task.prompt || task.id) && (
              <span className="w-full truncate text-xs text-muted-foreground">
                {task.title || task.prompt || task.id}
              </span>
            )}
            <div className="flex min-w-0 flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
              <span className="truncate">{task.display_name || task.project || '—'}</span>
              <span className="truncate">
                {history && task.continued_from
                  ? (typeof task.visibleTurns === 'number' ? `${task.visibleTurns} 轮` : '续聊') + ' · ' + task.id.slice(-6)
                  : task.worker_label || task.worker_id || ''}
              </span>
              <span className="ml-auto shrink-0">{formatTime(task.created_at)}</span>
            </div>
          </button>
        ))}
      </div>
    </>
  )
}
