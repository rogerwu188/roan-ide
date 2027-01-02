import { translate } from '@/i18n/i18n'
import type { SentMessage } from './project-chat'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTaskEvents } from './use-task-events'
import { mergeAdditions } from './project-chat-additions'
import { pollRoan } from './roan-poll'
import { getRoanProjectState } from './roan-project-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'
import { TASK_LIST_LIMIT } from './RoanTaskList'
import { isMyTask } from './task-labels'
import { latestFinishing } from './task-progress'
import type { RoanReceiptEvent, RoanTask, RoanTaskDetail } from '../../../../shared/roan/types'

export function useRoanTaskFeed(project: string, myName: string) {
  const { selectedTaskId: selectedId, mineOnly } = useRoanUi()
  const submitter = mineOnly ? myName : undefined
  const [list, setList] = useState<{
    project: string
    submitter?: string
    tasks?: RoanTask[]
    error: string | null
  } | null>(null)
  const [events, setEvents] = useState<RoanReceiptEvent[]>([])
  const [loading, setLoading] = useState(false)
  const [loadedDetail, setDetail] = useState<RoanTaskDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const currentList = list?.project === project && list.submitter === submitter ? list : null
  const selected = loadedDetail?.id === selectedId ? loadedDetail : null
  const finishing =
    selected &&
    latestFinishing(
      selected,
      currentList?.tasks?.find((task) => task.id === selectedId)
    )
  const detail =
    selected && finishing !== selected.finishing ? { ...selected, finishing } : selected
  const listGeneration = useRef(0)
  const refreshList = useCallback(async () => {
    if (getRoanProjectState().current !== project) {
      return
    }
    const generation = ++listGeneration.current
    const showError = (error: string): void => {
      setList((previous) => ({
        project,
        submitter,
        tasks:
          previous?.project === project && previous.submitter === submitter
            ? previous.tasks
            : undefined,
        error
      }))
    }
    setLoading(true)
    try {
      const receipts = window.api.roan.listEvents({ limit: 30 }).catch(() => undefined)
      const res = await window.api.roan.listTasks({
        limit: TASK_LIST_LIMIT,
        submitter,
        project: project || undefined
      })
      if (listGeneration.current !== generation) {
        return
      }
      if (res.ok && Array.isArray(res.tasks)) {
        setList({
          project,
          submitter,
          tasks: res.tasks.filter(
            (task) =>
              (!project || task.project === project) &&
              (submitter === undefined || isMyTask(task, submitter))
          ),
          error: null
        })
      } else {
        showError(
          res.errorMsg ||
            res.errorCode ||
            translate('roan.couldntLoadTaskList', 'Couldn’t load task list')
        )
      }
      const ev = await receipts
      if (ev?.ok && generation === listGeneration.current) {
        setEvents((ev.events ?? []).toReversed())
      }
    } catch {
      if (generation !== listGeneration.current) {
        return
      }
      showError(
        translate(
          'roan.couldntLoadTaskOrReceiptsRefreshToRetry',
          'Couldn’t load task or receipts. Refresh to retry.'
        )
      )
    }
    if (generation === listGeneration.current) {
      setLoading(false)
    }
  }, [project, submitter])

  const detailGeneration = useRef(0)
  const refreshDetail = useCallback(
    async (taskId: string) => {
      if (getRoanProjectState().current !== project || getRoanUiState().selectedTaskId !== taskId) {
        return
      }
      const generation = ++detailGeneration.current
      const isCurrent = (): boolean =>
        getRoanProjectState().current === project &&
        detailGeneration.current === generation &&
        getRoanUiState().selectedTaskId === taskId
      const showRetry = () =>
        setDetailError(
          translate(
            'roan.couldntLoadProgressRetryingAutomatically',
            'Couldn’t load progress. Retrying automatically.'
          )
        )
      try {
        const res = await window.api.roan.getTask(taskId)
        if (!isCurrent()) {
          return
        }
        if (res.ok && res.task?.id === taskId && (!project || res.task.project === project)) {
          const task = res.task
          setDetail((previous) =>
            previous?.id === task.id && previous.additions?.length
              ? { ...task, additions: mergeAdditions(previous.additions, task.additions) }
              : task
          )
          setDetailError(null)
        } else if (res.errorCode === 'NETWORK_ERROR' || res.errorCode?.startsWith('HTTP_5')) {
          showRetry()
        } else {
          setDetail(null)
          setDetailError(
            res.errorCode === 'PROJECT_FORBIDDEN'
              ? translate(
                  'roan.youDontHaveAccessToThisProject',
                  'You don’t have access to this project.'
                )
              : res.errorCode === 'NOT_FOUND'
                ? translate(
                    'roan.conversationMissingOrUnavailableSelectNewConversationTo',
                    'Conversation missing or unavailable. Select + New conversation to start again.'
                  )
                : translate(
                    'roan.cantLoadTaskDetailsTryAgainLater',
                    'Can’t load task details. Try again later.'
                  )
          )
        }
      } catch {
        if (isCurrent()) {
          showRetry()
        }
      }
    },
    [project]
  )

  const incoming = useTaskEvents(selectedId ?? undefined, refreshDetail)
  // Only expose the event stream after the detail confirms the selected project.
  const feed = detail ? incoming : { events: [] }
  const taskEvents = useMemo(() => feed.events.slice(-50), [feed.events])
  const invalidateList = () => {
    ++listGeneration.current
  }
  const invalidateDetail = () => {
    ++detailGeneration.current
  }
  useEffect(() => {
    const stop = pollRoan(refreshList, 5000)
    return () => {
      invalidateList()
      stop()
    }
  }, [refreshList, selectedId])

  useEffect(() => {
    setDetailError(null)
    if (!project || !selectedId) {
      setDetail(null)
    }
    if (!selectedId) {
      return
    }
    const stop = pollRoan(() => refreshDetail(selectedId), 3000)
    return () => {
      invalidateDetail()
      stop()
    }
  }, [project, selectedId, refreshDetail])

  const accepted = (task: SentMessage) => {
    const addition = task.addition
    if (addition) {
      ++detailGeneration.current
      setDetail((previous) => {
        const current = previous?.id === task.id ? previous : task
        return { ...current, additions: mergeAdditions(current.additions, [addition]) }
      })
      setDetailError(null)
      return
    }
    ++listGeneration.current
    ++detailGeneration.current
    // A submission receipt cannot authorize recovery. Wait for the authenticated detail poll.
    setDetail({ ...task, recovery_scope: undefined })
    setDetailError(null)
    setList((previous) => {
      const tasks = previous?.submitter === submitter ? previous?.tasks : undefined
      return {
        project,
        submitter,
        error: null,
        tasks: [task, ...(tasks ?? []).filter((t) => t.id !== task.id)]
      }
    })
    roanUi.selectTask(task.id)
  }
  return {
    selectedId,
    mineOnly,
    events,
    loading,
    detail,
    feed,
    taskEvents,
    detailError,
    currentList,
    refreshList,
    refreshDetail,
    accepted
  }
}
