import { useCallback, useState, useRef } from 'react'
import { toast } from 'sonner'
import { serverText } from './server-text'
import { useTranslate } from '@/i18n/use-translate'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import type { RoanSubmitResult } from '../../../../shared/roan/types'
import {
  modelErrorText,
  modelSubmitFields,
  submitNotes,
  taskModelText,
  type RoanModelOption
} from '../../../../shared/roan/task-model'
import type { ChatDraft } from './project-chat'
import {
  applyRoanProjectOptions,
  getRoanProjectState,
  refreshRoanProjects,
  selectRoanProject
} from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'
import { getRoanAuthState } from './roan-auth-state'

type Submission = {
  owner?: string
  allowDispatchTools?: boolean
  newTask: ReturnType<typeof getRoanUiState>['newTask']
  sourceProject?: string
  prompt: string
  title: string
  repo: string
  push: boolean
  baseRef: string
  project?: string
  projectsLoading: boolean
  files: ReturnType<ChatDraft['snapshot']>
  creatingProject: boolean
  needsRepo: boolean
  continueFrom?: string
  modelOption?: RoanModelOption
  modelMismatch: boolean
  effort?: string
}

export function useSubmitNewTask({
  owner,
  allowDispatchTools,
  newTask,
  sourceProject,
  prompt,
  title,
  repo,
  push,
  baseRef,
  project,
  projectsLoading,
  files,
  creatingProject,
  needsRepo,
  continueFrom,
  modelOption,
  modelMismatch,
  effort
}: Submission) {
  const t = useTranslate()
  const request = useRef<{ scope: string; id: string } | null>(null)
  const pending = files.items.some((item) => !item.id)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [projectNotice, setProjectNotice] = useState<string | null>(null)

  const submit = useCallback(async () => {
    const trimmed = prompt.trim()
    if (!trimmed) {
      setError(t('roan.enterATaskDescription', 'Enter a task description'))
      return
    }
    if (!project) {
      setProjectNotice(t('roan.selectAProject', 'Select a project'))
      return
    }
    if (busy || creatingProject || projectsLoading || files.busy || pending || needsRepo) {
      return
    }
    if (modelMismatch) {
      setError(taskModelText(t).mismatch)
      return
    }
    setBusy(true)
    setError(null)
    setProjectNotice(null)
    try {
      const scope = JSON.stringify([project, allowDispatchTools === true])
      if (request.current?.scope !== scope) {
        request.current = { scope, id: createNonSecureContextUuid() }
      }
      const res: RoanSubmitResult = await window.api.roan.submitTask({
        expectedOwner: owner,
        prompt: trimmed,
        title: title.trim() || undefined,
        repo: repo.trim() || undefined,
        push: repo.trim() ? push : undefined,
        baseRef: repo.trim() ? baseRef.trim() || undefined : undefined,
        project: project || undefined,
        continueFrom,
        ...(allowDispatchTools !== undefined ? { allowDispatchTools } : {}),
        ...(files.items.length
          ? { attachments: files.items.flatMap((item) => (item.id ? [item.id] : [])) }
          : {}),
        idempotencyKey: request.current.id,
        ...modelSubmitFields(modelOption, effort)
      })
      if (
        getRoanUiState().newTask !== newTask ||
        getRoanAuthState().status?.reviewOwner !== owner
      ) {
        return
      }
      if (res.ok && res.task) {
        if (project) {
          selectRoanProject(project)
        }
        const noticeId = `roan-task:${res.task.id}`
        toast.success(
          t('roan.taskSentToTheROANComputePool', 'Task sent to the ROAN compute pool'),
          {
            id: noticeId,
            description: res.task.title || undefined
          }
        )
        for (const [index, note] of submitNotes(res.task, serverText).entries()) {
          toast.info(note, { id: `${noticeId}:${index}` })
        }
        void window.api.roan
          .updateSettings({ lastModel: modelOption?.value })
          .catch(() => undefined)
        roanUi.closeNewTask()
        roanUi.openPanel('tasks')
        roanUi.selectTask(res.task.id)
      } else if (!sourceProject && res.errorCode === 'CLIENT_PROJECT_UNSET') {
        if (Array.isArray(res.projects) && res.projects.length > 0) {
          applyRoanProjectOptions(res.projects)
          setProjectNotice(t('roan.selectAProject', 'Select a project'))
        } else {
          await refreshRoanProjects()
          setProjectNotice(
            getRoanProjectState().projects.length > 0
              ? t('roan.selectAProject', 'Select a project')
              : null
          )
        }
      } else {
        setError(
          modelErrorText(res.errorCode, undefined, t) ||
            res.errorMsg ||
            res.errorCode ||
            t('roan.couldntSendTask', 'Couldn’t send task')
        )
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setBusy(false)
  }, [
    owner,
    allowDispatchTools,
    newTask,
    sourceProject,
    prompt,
    title,
    repo,
    push,
    baseRef,
    project,
    projectsLoading,
    files,
    pending,
    creatingProject,
    needsRepo,
    continueFrom,
    busy,
    modelOption,
    modelMismatch,
    effort,
    t
  ])

  const cantSend =
    busy ||
    Boolean(files.busy) ||
    pending ||
    !prompt.trim() ||
    creatingProject ||
    projectsLoading ||
    !project ||
    needsRepo ||
    modelMismatch

  return { submit, busy, error, setError, projectNotice, setProjectNotice, cantSend }
}
