import { serverText } from './server-text'
import { useTranslate } from '@/i18n/use-translate'
import React, { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import { RoanTaskPrompt } from './RoanTaskPrompt'
import { DispatchToolsOption, useDispatchTools } from './RoanDispatchTools'
import { toast } from 'sonner'
import { canRunRoanNative } from '../../../../shared/roan/execution-policy'
import { ExecutionSummary } from './ExecutionSummary'
import { useOptionalShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { ChatDraft } from './project-chat'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import type { RoanSubmitResult } from '../../../../shared/roan/types'
import {
  taskModelText,
  findModelOption,
  initialModel,
  modelErrorText,
  modelGroups,
  modelMatchesAdapter,
  modelSubmitFields,
  submitNotes,
  type RoanModelGroup
} from '../../../../shared/roan/task-model'
import { RoanModelPicker } from './RoanModelPicker'
import {
  currentRepository,
  poolRepository,
  repositoryBaseRef,
  type PickedRepository
} from './pool-workspace'
import { LinkedRepositorySelect, ProjectRepositorySetup } from './ProjectRepository'
import { RoanProjectPicker } from './RoanProjectSelect'
import {
  applyRoanProjectOptions,
  getRoanProjectState,
  projectOptionValue,
  refreshRoanProjects,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'
import { getRoanAuthState, useRoanAuth } from './roan-auth-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'

/** 读取可选模型与上次选择；任何失败都只剩「自动」，不提示、不挡派单。 */
async function loadModelChoices(): Promise<{ groups: RoanModelGroup[]; last?: string }> {
  const [models, settings] = await Promise.all([
    window.api.roan.listModels().catch(() => null),
    window.api.roan.getSettings().catch(() => null)
  ])
  return {
    groups: models?.ok ? modelGroups(models.models) : [],
    last: settings?.lastModel
  }
}

/** 新建任务：直接 POST /v1/tasks 派到 ROAN 算力池；绝不本地 AI 执行。 */
export function RoanNewTaskDialog(): React.JSX.Element | null {
  const t = useTranslate()

  const { newTask, workspace } = useRoanUi()
  const shortcut = useOptionalShortcutLabel('roan.newTask')
  const [push, setPush] = useState(true)
  const [creatingProject, setCreatingProject] = useState(false)
  const [title, setTitle] = useState(newTask.seed?.title ?? '')
  const [prompt, setPrompt] = useState(newTask.seed?.prompt ?? '')
  const [continueFrom] = useState(newTask.seed?.continueFrom)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [projectNotice, setProjectNotice] = useState<string | null>(null)
  const [repoNotice, setRepoNotice] = useState<string | null>(null)
  const [dialogEl, setDialogEl] = useState<HTMLDivElement | null>(null)
  const { status } = useRoanAuth()
  const { current, loading, projects } = useRoanProjects()
  const sourceProject = continueFrom ? newTask.seed?.project?.trim() : undefined
  const project = continueFrom ? sourceProject : current
  const dispatch = useDispatchTools(!continueFrom && !creatingProject)
  const allowDispatchTools = dispatch.enabled
  const [checkout, setCheckout] = useState<PickedRepository | null>(null)
  const option = projects.find((item) => projectOptionValue(item) === project)
  // A project with its own repositories offers only those. Free text is for the other cases.
  const target = continueFrom || creatingProject ? undefined : option
  const defaults = poolRepository(target, target && workspace)
  // The project being created must not inherit the repository of the one shown before it.
  const checkoutScope = creatingProject ? '\0new' : (project ?? '')
  const { repo, baseRef } = target
    ? currentRepository(defaults, checkoutScope, checkout)
    : checkout?.project === checkoutScope
      ? checkout
      : { repo: '', baseRef: '' }
  const needsRepo = defaults.repos.length > 0 && !repo
  const projectsLoading = !continueFrom && loading
  const owner = status?.reviewOwner
  const draft = useMemo(
    () =>
      new ChatDraft({ project: project ?? '', expectedOwner: owner ?? '' }, continueFrom ?? null),
    [project, owner, continueFrom]
  )
  const files = useSyncExternalStore(draft.subscribe, draft.snapshot)
  const pending = files.items.some((item) => !item.id)
  const canAttach = Boolean(project && owner && !projectsLoading && !creatingProject)
  const currentDraft = (): boolean =>
    getRoanUiState().newTask === newTask &&
    getRoanAuthState().status?.reviewOwner === owner &&
    (sourceProject ?? getRoanProjectState().current) === project
  const request = React.useRef<{ scope: string; id: string } | null>(null)
  const [modelChoices, setModelChoices] = useState<RoanModelGroup[]>([])
  const [model, setModel] = useState('')
  const [effort, setEffort] = useState<string | undefined>(undefined)
  const modelOption = model ? findModelOption(modelChoices, model) : undefined
  const modelMismatch = !modelMatchesAdapter(modelOption)

  useEffect(() => {
    let alive = true
    void loadModelChoices().then(({ groups, last }) => {
      if (!alive) {
        return
      }
      const picked = initialModel(groups, last)
      setModelChoices(groups)
      setModel(picked)
      setEffort(findModelOption(groups, picked)?.defaultEffort)
    })
    return () => {
      alive = false
    }
  }, [])

  useEffect(() => {
    if (!continueFrom) {
      void refreshRoanProjects()
    }
  }, [continueFrom])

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
        expectedOwner: status?.reviewOwner,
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
      if (getRoanUiState().newTask !== newTask) {
        return
      }
      if (res.ok && res.task) {
        if (project) {
          selectRoanProject(project)
        }
        toast.success(
          t('roan.taskSentToTheROANComputePool', 'Task sent to the ROAN compute pool'),
          {
            description: res.task.title || undefined
          }
        )
        for (const note of submitNotes(res.task, serverText)) {
          toast.info(note)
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
    status?.reviewOwner,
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

  if (!newTask.open) {
    return null
  }

  return (
    <div
      ref={setDialogEl}
      className="fixed inset-0 z-[85] flex items-start justify-center bg-black/45 p-6 pt-[8vh]"
      role="dialog"
      aria-modal="true"
      aria-label={t('roan.newTask', 'New task')}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) {
          roanUi.closeNewTask()
        }
      }}
    >
      <div className="flex max-h-full w-full max-w-2xl flex-col gap-4 overflow-y-auto rounded-xl border border-border bg-dialog-surface p-5 text-foreground shadow-2xl">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold">{t('roan.newTask', 'New task')}</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {t(
                'roan.theTaskRunsInTheROANComputePool',
                'The task runs in the ROAN compute pool. No AI runs locally.'
              )}
            </p>
          </div>
          {shortcut ? (
            <kbd className="max-w-[40%] truncate rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">
              {shortcut}
            </kbd>
          ) : null}
        </div>

        {continueFrom ? (
          <div className="rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs">
            {t('roan.continueTask', 'Continue task')}
          </div>
        ) : null}

        <RoanTaskPrompt
          draft={draft}
          prompt={prompt}
          setPrompt={setPrompt}
          busy={busy}
          canAttach={canAttach}
          currentDraft={currentDraft}
        />
        <div className="space-y-1">
          {continueFrom && !sourceProject ? (
            <div className="text-xs text-destructive">
              {t(
                'roan.cantVerifyTheOriginalProjectRefreshTaskDetails',
                'Can’t verify the original project. Refresh task details and retry.'
              )}
            </div>
          ) : sourceProject ? (
            <div className="text-xs">
              {t('roan.useOriginalProject', 'Use original project')}{' '}
              <strong>{sourceProject}</strong>
            </div>
          ) : (
            <RoanProjectPicker
              id="roan-new-task-project"
              testId="roan-project-select"
              portalContainer={dialogEl}
              onCreatingChange={(next) => {
                setCreatingProject(next)
                if (next) {
                  setRepoNotice(null)
                }
              }}
              disabled={busy || Boolean(files.busy) || files.items.length > 0}
              createWithAdapter
              createRepo={repo.trim() || undefined}
              onProjectCreated={(result) => {
                setProjectNotice(null)
                setRepoNotice(result.repoError ?? null)
              }}
            />
          )}
          {projectNotice && !project && !creatingProject ? (
            <div className="text-xs text-destructive" data-testid="roan-project-notice">
              {projectNotice}
            </div>
          ) : null}
          {repoNotice && !creatingProject ? (
            <div
              className="truncate text-xs text-destructive"
              title={repoNotice}
              role="status"
              data-testid="roan-project-repo-notice"
            >
              {repoNotice}
            </div>
          ) : null}
        </div>

        <DispatchToolsOption choice={dispatch} disabled={busy || !!files.busy || projectsLoading} />
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1 sm:col-span-2">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-repo">
              {t('roan.repository', 'Repository')}
            </label>
            {!target ? (
              <Input
                id="roan-task-repo"
                placeholder={t(
                  'roan.optionalGitHubOwnerNameOrCloneURL',
                  'Optional GitHub owner/name or clone URL'
                )}
                value={repo}
                onChange={(e) => {
                  setCheckout({ project: checkoutScope, repo: e.target.value, baseRef: '' })
                  if (!e.target.value.trim()) {
                    setPush(true)
                  }
                }}
              />
            ) : defaults.repos.length ? (
              <LinkedRepositorySelect
                id="roan-task-repo"
                className="w-full min-w-0 truncate rounded-md border bg-background px-2 py-1.5 text-xs"
                repos={defaults.repos}
                repo={repo}
                disabled={busy}
                onChange={(value) =>
                  setCheckout({
                    project: checkoutScope,
                    repo: value,
                    baseRef: repositoryBaseRef(target, workspace, value)
                  })
                }
              />
            ) : (
              <ProjectRepositorySetup
                key={checkoutScope}
                project={checkoutScope}
                workspace={workspace}
                disabled={busy || projectsLoading}
                canSend={!cantSend}
                onSend={() => void submit()}
              />
            )}
          </div>
          <div className="space-y-1">
            <label
              className="text-xs font-medium text-muted-foreground"
              htmlFor="roan-task-base-ref"
            >
              {t('roan.baseBranchBaseRef', 'Base branch (base_ref)')}
            </label>
            <Input
              id="roan-task-base-ref"
              placeholder={t('roan.defaultBranch', 'Default branch')}
              disabled={!repo.trim()}
              value={baseRef}
              onChange={(e) =>
                setCheckout({ project: checkoutScope, repo, baseRef: e.target.value })
              }
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-title">
              {t('roan.titleOptional', 'Title (optional)')}
            </label>
            <Input
              id="roan-task-title"
              placeholder={t(
                'roan.defaultsToTheFirstLineOfTheDescription',
                'Defaults to the first line of the description'
              )}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </div>
        </div>
        <RoanModelPicker
          groups={modelChoices}
          model={model}
          effort={effort}
          option={modelOption}
          disabled={busy}
          portalContainer={dialogEl}
          onModelChange={(value) => {
            setModel(value)
            setEffort(findModelOption(modelChoices, value)?.defaultEffort)
            setError(null)
          }}
          onEffortChange={setEffort}
        />
        {modelMismatch ? (
          <div className="text-xs text-destructive">{taskModelText(t).mismatch}</div>
        ) : null}

        {repo.trim() ? (
          <label className="flex items-center gap-2 text-xs" htmlFor="roan-task-push">
            <Checkbox
              id="roan-task-push"
              checked={push}
              onCheckedChange={(value) => setPush(value === true)}
              disabled={busy}
            />
            <span>
              {t('roan.pushResultsTo', 'Push results to')}{' '}
              <code>{t('roan.arTaskId', 'ar/<task-id>')}</code> {t('roan.whenDone', 'when done')}
            </span>
          </label>
        ) : null}

        {error ? <div className="text-xs text-destructive">{error}</div> : null}

        <div className="flex flex-wrap items-center justify-end gap-2">
          {canRunRoanNative(status) && (
            <div className="min-w-0 flex-1 basis-64">
              <ExecutionSummary
                mode="pool"
                host={t('roan.assignedByROANComputePool', 'Assigned by ROAN compute pool')}
                status={status}
              />
            </div>
          )}
          <Button type="button" variant="ghost" onClick={() => roanUi.closeNewTask()}>
            {t('roan.cancel', 'Cancel')}
          </Button>
          <Button type="button" disabled={cantSend} onClick={() => void submit()}>
            {busy ? t('roan.sending', 'Sending…') : t('roan.sendTask', 'Send task')}
          </Button>
        </div>
      </div>
    </div>
  )
}
