import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChatDraft, chatHeads } from './project-chat'
import { ChatComposer, Transcript } from './RoanProjectChat'
import { useRoanAuth } from './roan-auth-state'
import { pollRoan } from './roan-poll'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { taskResultBranch } from '../../../../shared/roan/task-repository'
import type {
  RoanReceiptEvent,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent
} from '../../../../shared/roan/types'
import { RoanTaskDetails, formatTime } from './RoanTaskDetails'
import { RoanProjectPicker } from './RoanProjectSelect'
import { getRoanProjectState, projectOptionValue, refreshRoanProjects, selectRoanProject, useRoanProjects } from './roan-project-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'
import { RoanTaskList, roanStatusLabel, roanStatusTone, TASK_LIST_LIMIT } from './RoanTaskList'

export { roanStatusLabel, roanStatusTone }

export function findTaskBranch(detail: RoanTaskDetail | null | undefined): string | null {
  return taskResultBranch(detail)?.name ?? null
}

export function RoanTaskPanel({ drafts }: { drafts: Map<string, ChatDraft> }): React.JSX.Element {
  const { current: project } = useRoanProjects()
  return <ProjectPanel key={project} project={project} drafts={drafts} />
}

function ProjectPanel({ project, drafts }: {
  project: string
  drafts: Map<string, ChatDraft>
}): React.JSX.Element {
  const [allTasks, setAllTasks] = useState(false)
  const history = Boolean(project) && !allTasks
  const { status } = useRoanAuth()
  const { projects, loaded, error } = useRoanProjects()
  const expectedOwner = status?.reviewOwner ?? ''
  const scope = useMemo(() => ({ project, expectedOwner }), [project, expectedOwner])
  const allowed = Boolean(project && expectedOwner && status?.configured && status.me && loaded &&
    !error && projects.some(p => projectOptionValue(p) === project))
  const [list, setList] = useState<{
    project: string
    tasks?: RoanTask[]
    error: string | null
  } | null>(null)
  const [events, setEvents] = useState<RoanReceiptEvent[]>([])
  const [loading, setLoading] = useState(false)
  const { selectedTaskId: selectedId } = useRoanUi()
  const [loadedDetail, setDetail] = useState<RoanTaskDetail | null>(null)
  const detail = loadedDetail?.id === selectedId ? loadedDetail : null
  const [taskEvents, setTaskEvents] = useState<RoanTaskEvent[]>([])
  const [detailError, setDetailError] = useState<string | null>(null)
  const [cancelBusy, setCancelBusy] = useState(false)
  const composerDrafts = useMemo(() => {
    function forMode(mode: string) {
      const key = JSON.stringify([scope.expectedOwner, scope.project, selectedId, mode])
      let value = drafts.get(key)
      if (!value) {
        value = new ChatDraft(scope, selectedId)
        drafts.set(key, value)
      }
      return value
    }
    return { pool: forMode('pool'), local: forMode('local'), ssh: forMode('ssh') }
  }, [drafts, scope, selectedId])

  const currentList = list?.project === project ? list : null
  const listGeneration = useRef(0)
  const refreshList = useCallback(async () => {
    if (getRoanProjectState().current !== project) {
      return
    }
    const generation = ++listGeneration.current
    const showError = (error: string): void => {
      setList((previous) => ({
        project,
        tasks: previous?.project === project ? previous.tasks : undefined,
        error
      }))
    }
    setLoading(true)
    try {
      const res = await window.api.roan.listTasks({
        limit: TASK_LIST_LIMIT,
        project: project || undefined
      })
      if (listGeneration.current !== generation) {
        return
      }
      if (res.ok && Array.isArray(res.tasks)) {
        setList({ project, tasks: res.tasks.filter(t => !project || t.project === project), error: null })
      } else {
        showError(res.errorMsg || res.errorCode || '读取任务列表失败')
      }
      const ev = await window.api.roan.listEvents({ limit: 30 })
      if (ev.ok && generation === listGeneration.current) {
        setEvents((ev.events ?? []).toReversed())
      }
    } catch {
      if (generation !== listGeneration.current) {
        return
      }
      showError('任务或回执读取失败，请刷新重试。')
    }
    if (generation === listGeneration.current) {
      setLoading(false)
    }
  }, [project])

  const detailGeneration = useRef(0)
  const refreshDetail = useCallback(async (taskId: string) => {
    if (getRoanProjectState().current !== project || getRoanUiState().selectedTaskId !== taskId) {
      return
    }
    const generation = ++detailGeneration.current
    const isCurrent = (): boolean =>
      getRoanProjectState().current === project && detailGeneration.current === generation && getRoanUiState().selectedTaskId === taskId
    try {
      const res = await window.api.roan.getTask(taskId)
      if (!isCurrent()) {
        return
      }
      if (res.ok && res.task?.id === taskId && (!project || res.task.project === project)) {
        setDetail(res.task)
        setDetailError(null)
      } else {
        setDetail(null)
        setDetailError('无法读取本项目任务，请检查权限后重试。')
        return
      }
      const ev = await window.api.roan.getTaskEvents(taskId)
      if (isCurrent() && ev.ok) {
        setTaskEvents(ev.events ?? [])
      }
    } catch {
      if (isCurrent()) {
        setDetailError('读取进度失败，正在自动重试。')
      }
    }
  }, [project])

  useEffect(() => {
    const stop = pollRoan(refreshList, 5000)
    return () => {
      ++listGeneration.current
      stop()
    }
  }, [refreshList, selectedId])

  useEffect(() => {
    setDetailError(null)
    setTaskEvents([])
    if (!selectedId) {
      setDetail(null)
      return
    }
    const stop = pollRoan(() => refreshDetail(selectedId), 3000)
    return () => {
      ++detailGeneration.current
      stop()
    }
  }, [selectedId, refreshDetail])

  const chat = allowed && (!selectedId || detail?.kind === 'run')
  const tasks = currentList?.tasks
  const heads = history && tasks ? chatHeads(tasks, project) : tasks
  const branch = taskResultBranch(detail)
  const active = detail && !['succeeded', 'failed', 'cancelled'].includes(detail.status)

  const cancelTask = useCallback(async () => {
    if (!selectedId || cancelBusy) {
      return
    }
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
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '取消失败')
    }
    setCancelBusy(false)
  }, [selectedId, cancelBusy, refreshDetail, refreshList])

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[min(35%,320px)_minmax(0,1fr)] gap-2 overflow-hidden">
      <div className="flex min-h-0 min-w-0 flex-col overflow-auto rounded-lg border border-border">
        <div className="border-b border-border px-3 py-2" data-testid="roan-task-project-bar">
          <RoanProjectPicker
            id="roan-task-project"
            allowAll
            showLabel={false}
            testId="roan-task-project-select"
          />
        </div>
        {project && (
          <div className="flex flex-wrap gap-1 border-b px-3 py-2">
            <Button size="xs" disabled={!allowed} onClick={() => roanUi.selectTask(null)}>＋ 新对话</Button>
            <Button size="xs" variant="outline" onClick={() => setAllTasks(value => !value)}>
              {history ? '全部任务' : '历史会话'}
            </Button>
          </div>
        )}
        <RoanTaskList
          history={history}
          tasks={heads}
          error={currentList?.error ?? null}
          loading={loading || !currentList}
          selectedId={selectedId}
          onRefresh={() => void refreshList()}
        />
        <div className="max-h-40 overflow-auto border-t border-border px-3 py-2">
          <div className="mb-1 text-[11px] font-semibold text-muted-foreground">
            最新回执（全部项目）
          </div>
          {events.length === 0 ? (
            <div className="text-[11px] text-muted-foreground">暂无回执</div>
          ) : (
            <ul className="space-y-1">
              {events.slice(0, 8).map((ev) => (
                <li key={ev.seq} className="truncate text-[11px] text-muted-foreground">
                  <span className="mr-1 text-foreground">{ev.type}</span>
                  {ev.title || ev.task_id}
                  <span className="ml-1">{formatTime(ev.ts)}</span>
                  {ev.branch ? (
                    <button
                      type="button"
                      className="block max-w-full truncate text-primary hover:underline"
                      onClick={() => {
                        if (project && ev.project !== project) selectRoanProject('')
                        roanUi.selectTask(ev.task_id)
                      }}
                    >
                      结果分支 {ev.branch}
                    </button>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="flex min-h-0 flex-col overflow-hidden rounded-lg border border-border">
        {!selectedId ? (
          <div className="flex flex-1 items-center justify-center text-xs text-muted-foreground">
            {allowed ? '新对话 · 从一条项目消息开始' : '请选择有权访问的项目，或查看左侧任务'}
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5">
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-semibold text-foreground">
                  {detail?.title || detail?.prompt || selectedId}
                </div>
                <div className="truncate font-mono text-[11px] text-muted-foreground">
                  {selectedId}
                </div>
              </div>
              {detail ? (
                <span
                  className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${roanStatusTone(detail.status)}`}
                >
                  {roanStatusLabel(detail.status)}
                </span>
              ) : null}
              {branch && !branch.unpublished ? (
                <Button
                  type="button"
                  size="xs"
                  variant="outline"
                  onClick={() =>
                    roanUi.openDiff({
                      taskId: selectedId,
                      ref: branch.name,
                      label: branch.name,
                      repo: detail?.repo ?? undefined,
                      project: detail?.project ?? undefined
                    })
                  }
                >
                  查看 Diff
                </Button>
              ) : null}
              <Button
                type="button"
                size="xs"
                variant="outline"
                disabled={(!allowed && Boolean(project)) || !detail?.project || detail.kind !== 'run' || Boolean(detailError)}
                title={detail?.project ? undefined : '等待确认原任务所属项目'}
                onClick={() =>
                  roanUi.openNewTask({
                    continueFrom: selectedId,
                    project: detail?.project ?? undefined,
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
            {detailError ? (
              <div className="px-4 py-2 text-xs text-destructive">
                {detailError}
                <Button size="xs" variant="ghost" onClick={() => void refreshDetail(selectedId)}>重试</Button>
              </div>
            ) : null}
            {detail && chat ? (
              <Transcript key={selectedId} task={detail} scope={scope} events={taskEvents}
                details={<RoanTaskDetails detail={detail} branch={branch} taskEvents={taskEvents} />} />
            ) : (
              <div className="min-h-0 flex-1 space-y-4 overflow-auto px-4 py-3">
                {detail ? <RoanTaskDetails detail={detail} branch={branch} taskEvents={taskEvents} />
                  : !detailError && <div className="text-xs text-muted-foreground">加载中…</div>}
              </div>
            )}
          </div>
        )}
        {project && !expectedOwner && <div className="p-2 text-xs text-destructive">
          无法确认当前账号，请重新登录后聊天。
        </div>}
        {error && <Button size="xs" variant="outline" onClick={() => void refreshRoanProjects()}>
          项目权限读取失败，重试
        </Button>}
        {chat && <ChatComposer drafts={composerDrafts} task={detail} enabled={!detailError} accepted={task => {
          ++listGeneration.current
          ++detailGeneration.current
          setDetail(task)
          setDetailError(null)
          setTaskEvents([])
          setList(previous => ({
            project, error: null,
            tasks: [task, ...(previous?.tasks ?? []).filter(t => t.id !== task.id)]
          }))
          roanUi.selectTask(task.id)
        }} />}
      </div>
    </div>
  )
}
