import React, { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'
import { useOptionalShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import type { RoanSubmitResult } from '../../../../shared/roan/types'
import { RoanProjectPicker } from './RoanProjectSelect'
import {
  applyRoanProjectOptions,
  getRoanProjectState,
  refreshRoanProjects,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'
import { useRoanAuth } from './roan-auth-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'

/** 新建任务：直接 POST /v1/tasks 派到 ROAN 算力池；绝不本地 AI 执行。 */
export function RoanNewTaskDialog(): React.JSX.Element | null {
  const { newTask } = useRoanUi()
  const shortcut = useOptionalShortcutLabel('roan.newTask')
  const [repo, setRepo] = useState('')
  const [push, setPush] = useState(true)
  const [creatingProject, setCreatingProject] = useState(false)
  const [baseRef, setBaseRef] = useState('')
  const [title, setTitle] = useState(newTask.seed?.title ?? '')
  const [prompt, setPrompt] = useState(newTask.seed?.prompt ?? '')
  const [continueFrom] = useState(newTask.seed?.continueFrom)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [projectNotice, setProjectNotice] = useState<string | null>(null)
  const [repoNotice, setRepoNotice] = useState<string | null>(null)
  const [dialogEl, setDialogEl] = useState<HTMLDivElement | null>(null)
  const { status } = useRoanAuth()
  const { current, loading } = useRoanProjects()
  const sourceProject = continueFrom ? newTask.seed?.project?.trim() : undefined
  const project = continueFrom ? sourceProject : current
  const projectsLoading = !continueFrom && loading
  const [idempotencyKey] = useState(createNonSecureContextUuid)

  useEffect(() => {
    if (!continueFrom) {
      void refreshRoanProjects()
    }
  }, [continueFrom])

  const submit = useCallback(async () => {
    const trimmed = prompt.trim()
    if (!trimmed) {
      setError('请填写任务说明')
      return
    }
    if (!project) {
      setProjectNotice('请选择项目')
      return
    }
    if (busy || creatingProject || projectsLoading) {
      return
    }
    setBusy(true)
    setError(null)
    setProjectNotice(null)
    try {
      const res: RoanSubmitResult = await window.api.roan.submitTask({
        expectedOwner: status?.reviewOwner,
        prompt: trimmed,
        title: title.trim() || undefined,
        repo: repo.trim() || undefined,
        push: repo.trim() ? push : undefined,
        baseRef: repo.trim() ? baseRef.trim() || undefined : undefined,
        project: project || undefined,
        continueFrom,
        idempotencyKey
      })
      if (getRoanUiState().newTask !== newTask) {
        return
      }
      if (res.ok && res.task) {
        if (project) {
          selectRoanProject(project)
        }
        toast.success('已派单到 ROAN 算力池', {
          description: res.task.title || res.task.id
        })
        roanUi.closeNewTask()
        roanUi.openPanel('tasks')
        roanUi.selectTask(res.task.id)
      } else if (!sourceProject && res.errorCode === 'CLIENT_PROJECT_UNSET') {
        if (Array.isArray(res.projects) && res.projects.length > 0) {
          applyRoanProjectOptions(res.projects)
          setProjectNotice('请选择项目')
        } else {
          await refreshRoanProjects()
          setProjectNotice(getRoanProjectState().projects.length > 0 ? '请选择项目' : null)
        }
      } else {
        setError(res.errorMsg || res.errorCode || '派单失败')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setBusy(false)
  }, [
    status?.reviewOwner,
    newTask,
    sourceProject,
    prompt,
    title,
    repo,
    push,
    baseRef,
    project,
    projectsLoading,
    idempotencyKey,
    creatingProject,
    continueFrom,
    busy
  ])

  if (!newTask.open) {
    return null
  }

  return (
    <div
      ref={setDialogEl}
      className="fixed inset-0 z-[85] flex items-start justify-center bg-black/45 p-6 pt-[8vh]"
      role="dialog"
      aria-modal="true"
      aria-label="新建任务"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) {
          roanUi.closeNewTask()
        }
      }}
    >
      <div className="flex max-h-full w-full max-w-2xl flex-col gap-4 overflow-y-auto rounded-xl border border-border bg-dialog-surface p-5 text-foreground shadow-2xl">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold">新建任务</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              任务将直接派到 ROAN 算力池执行，不在本机运行 AI。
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
            接着任务 <span className="font-mono">{continueFrom}</span> 继续（continue_from）
          </div>
        ) : null}

        <div className="space-y-2">
          <label className="text-xs font-medium" htmlFor="roan-task-prompt">
            任务说明
          </label>
          <Textarea
            id="roan-task-prompt"
            autoFocus
            rows={6}
            placeholder="描述要做什么，例如：修复登录页在 Safari 下的布局错位，并补充测试"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
          />
        </div>

        <div className="space-y-1">
          {continueFrom && !sourceProject ? (
            <div className="text-xs text-destructive">
              无法确认原任务所属项目，请刷新任务详情后重试。
            </div>
          ) : sourceProject ? (
            <div className="text-xs">
              沿用原任务项目 <strong>{sourceProject}</strong>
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
              disabled={busy}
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

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1 sm:col-span-2">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-repo">
              仓库
            </label>
            <Input
              id="roan-task-repo"
              placeholder="可选：GitHub 仓库 owner/name 或克隆地址"
              value={repo}
              onChange={(e) => {
                setRepo(e.target.value)
                if (!e.target.value.trim()) {
                  setPush(true)
                  setBaseRef('')
                }
              }}
            />
          </div>
          <div className="space-y-1">
            <label
              className="text-xs font-medium text-muted-foreground"
              htmlFor="roan-task-base-ref"
            >
              基线分支（base_ref）
            </label>
            <Input
              id="roan-task-base-ref"
              placeholder="仓库默认分支"
              disabled={!repo.trim()}
              value={baseRef}
              onChange={(e) => setBaseRef(e.target.value)}
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-title">
              标题（可选）
            </label>
            <Input
              id="roan-task-title"
              placeholder="自动取任务说明首行"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </div>
        </div>
        {repo.trim() ? (
          <label className="flex items-center gap-2 text-xs" htmlFor="roan-task-push">
            <Checkbox
              id="roan-task-push"
              checked={push}
              onCheckedChange={(value) => setPush(value === true)}
              disabled={busy}
            />
            <span>
              任务完成后将结果推送到 <code>ar/&lt;任务号&gt;</code> 分支
            </span>
          </label>
        ) : null}

        {error ? <div className="text-xs text-destructive">{error}</div> : null}

        <div className="flex items-center justify-end gap-2">
          <Button type="button" variant="ghost" onClick={() => roanUi.closeNewTask()}>
            取消
          </Button>
          <Button
            type="button"
            disabled={busy || !prompt.trim() || creatingProject || projectsLoading || !project}
            onClick={() => void submit()}
          >
            {busy ? '派单中…' : '派发任务'}
          </Button>
        </div>
      </div>
    </div>
  )
}
