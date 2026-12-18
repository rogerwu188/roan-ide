import React, { useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { useActiveWorktree } from '@/store/workspaces/selection/use-selected-worktree'
import type { RoanRepoInfo, RoanSubmitResult } from '../../../../shared/roan/types'
import { RoanProjectPicker } from './RoanProjectSelect'
import {
  applyRoanProjectOptions,
  getRoanProjectState,
  refreshRoanProjects,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

function newIdempotencyKey(): string {
  try {
    return crypto.randomUUID()
  } catch {
    return `k_${Date.now()}_${Math.random().toString(36).slice(2)}`
  }
}

/** 新建任务：直接 POST /v1/tasks 派到 ROAN 算力池；绝不本地 AI 执行。 */
export function RoanNewTaskDialog(): React.JSX.Element | null {
  const activeWorktree = useActiveWorktree()
  const cwd = activeWorktree?.path ?? null
  const [repoInfo, setRepoInfo] = useState<RoanRepoInfo | null>(null)
  const [repo, setRepo] = useState('')
  const [baseRef, setBaseRef] = useState('')
  const [title, setTitle] = useState('')
  const [prompt, setPrompt] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [projectNotice, setProjectNotice] = useState<string | null>(null)
  const [dialogEl, setDialogEl] = useState<HTMLDivElement | null>(null)
  const { projects, current: project, loaded: projectsLoaded } = useRoanProjects()
  const idempotencyKeyRef = useRef<string>(newIdempotencyKey())
  const continueFromRef = useRef<string | null>(null)
  const seededRef = useRef(false)

  useEffect(() => {
    const seed = roanUiSeed()
    if (seededRef.current || !seed) {
      return
    }
    seededRef.current = true
    if (typeof seed.prompt === 'string') {
      setPrompt(seed.prompt)
    }
    if (typeof seed.title === 'string') {
      setTitle(seed.title)
    }
    continueFromRef.current = seed.continueFrom ?? null
  }, [])

  useEffect(() => {
    void refreshRoanProjects()
  }, [])

  useEffect(() => {
    let alive = true
    if (!cwd) {
      setRepoInfo(null)
      return
    }
    void window.api.roan.repoInfo(cwd).then((info) => {
      if (!alive) {
        return
      }
      setRepoInfo(info)
      if (info.ok) {
        if (info.repo) {
          setRepo((prev) => prev || info.repo || '')
        }
        if (info.branch) {
          setBaseRef((prev) => prev || info.branch || '')
        }
      }
    })
    return () => {
      alive = false
    }
  }, [cwd])

  const continueFrom = continueFromRef.current

  const submit = useCallback(async () => {
    const trimmed = prompt.trim()
    if (!trimmed) {
      setError('请填写任务说明')
      return
    }
    if (projectsLoaded && projects.length > 0 && !project) {
      setProjectNotice('请选择项目')
      return
    }
    if (busy) {
      return
    }
    setBusy(true)
    setError(null)
    setProjectNotice(null)
    try {
      const res: RoanSubmitResult = await window.api.roan.submitTask({
        prompt: trimmed,
        title: title.trim() || undefined,
        repo: repo.trim() || undefined,
        baseRef: baseRef.trim() || undefined,
        project: project || undefined,
        continueFrom: continueFrom ?? undefined,
        idempotencyKey: idempotencyKeyRef.current,
        cwd: cwd ?? undefined
      })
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
        return
      }
      if (res.errorCode === 'CLIENT_PROJECT_UNSET') {
        if (Array.isArray(res.projects) && res.projects.length > 0) {
          applyRoanProjectOptions(res.projects)
          setProjectNotice('请选择项目')
        } else {
          await refreshRoanProjects()
          setProjectNotice(getRoanProjectState().projects.length > 0 ? '请选择项目' : null)
        }
        return
      }
      setError(res.errorMsg || res.errorCode || '派单失败')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }, [prompt, title, repo, baseRef, project, projects, projectsLoaded, continueFrom, cwd, busy])

  if (!roanUiIsNewTaskOpen()) {
    return null
  }

  const repoHint = cwd
    ? repoInfo?.ok
      ? `${repoInfo.repo || '未识别仓库'} · 当前分支 ${repoInfo.branch || '未知'}`
      : repoInfo?.error || '当前工作区不是 Git 仓库，可手动填写仓库与分支'
    : '未打开工作区，可手动填写仓库与分支'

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
      <div className="flex w-full max-w-2xl flex-col gap-4 rounded-xl border border-border bg-dialog-surface p-5 text-foreground shadow-2xl">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold">新建任务</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              任务将直接派到 ROAN 算力池执行，不在本机运行 AI。
            </p>
          </div>
          <span className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">
            ⌘N / Ctrl+N
          </span>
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
          <RoanProjectPicker
            id="roan-task-project"
            testId="roan-project-select"
            portalContainer={dialogEl}
          />
          {projectNotice ? (
            <div className="text-xs text-destructive" data-testid="roan-project-notice">
              {projectNotice}
            </div>
          ) : null}
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-repo">
              仓库（owner/name）
            </label>
            <Input
              id="roan-task-repo"
              placeholder="owner/name"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-base-ref">
              基线分支（base_ref）
            </label>
            <Input
              id="roan-task-base-ref"
              placeholder="main"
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
        <div className="text-[11px] text-muted-foreground">{repoHint}</div>

        {error ? <div className="text-xs text-destructive">{error}</div> : null}

        <div className="flex items-center justify-end gap-2">
          <Button type="button" variant="ghost" onClick={() => roanUi.closeNewTask()}>
            取消
          </Button>
          <Button type="button" disabled={busy || !prompt.trim()} onClick={() => void submit()}>
            {busy ? '派单中…' : '派发任务'}
          </Button>
        </div>
      </div>
    </div>
  )
}

// These two accessors keep the component free of stale closures while reading the tiny external store.
function roanUiSeed(): { prompt?: string; title?: string; continueFrom?: string } | null {
  return getRoanUiState().newTask.seed
}
function roanUiIsNewTaskOpen(): boolean {
  return getRoanUiState().newTask.open
}
