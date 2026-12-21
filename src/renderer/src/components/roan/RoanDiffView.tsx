import React, { useEffect, useMemo, useState } from 'react'
import { Button } from '@/components/ui/button'
import { useActiveWorktree } from '@/store/workspaces/selection/use-selected-worktree'
import type {
  RoanDiffFile,
  RoanDiffResponse,
  RoanLineComment,
  RoanMergeInput,
  RoanReviewScope
} from '../../../../shared/roan/types'
import { roanUi, type RoanDiffTarget } from './roan-ui-state'
import { useRoanAuth } from './roan-auth-state'
import { DiffLineRow } from './DiffLineRow'
import { useRoanReviewComments } from './use-roan-review-comments'

const COMMIT_SHA = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i

function commentKey(file: string, side: 'new' | 'old', line: number): string {
  return `${file}::${side}::${line}`
}

export function RoanDiffView({ target }: { target: RoanDiffTarget }): React.JSX.Element {
  const cwd = useActiveWorktree()?.path ?? ''
  const { status } = useRoanAuth()
  const owner = status?.reviewOwner ?? ''
  const { taskId, project, repo, ref, label } = target
  const scope = useMemo(
    () => ({ owner, taskId, project, repo, ref }),
    [owner, taskId, project, repo, ref]
  )
  return <TaskReview key={JSON.stringify([cwd, scope])} scope={scope} cwd={cwd} label={label} />
}

function TaskReview({
  scope,
  cwd,
  label
}: {
  scope: RoanReviewScope
  cwd: string
  label?: string
}): React.JSX.Element {
  const { ref: refName, repo } = scope
  const [diff, setDiff] = useState<RoanDiffResponse | null>(null)
  const [refresh, setRefresh] = useState(0)
  const [activeFile, setActiveFile] = useState<string | null>(null)
  const [mergeBusy, setMergeBusy] = useState(false)
  const [mergeMessage, setMergeMessage] = useState<string | null>(null)
  const review = useRoanReviewComments(scope)
  const { comments, draft, setDraft, saveDraft, removeComment } = review
  const loading = Boolean(cwd && !diff)
  const error = !cwd
    ? '请先打开一个本地 Git 工作区，再查看 Diff'
    : diff && (!diff.ok || !diff.fetched)
      ? diff.error || '拉取任务分支失败，请刷新'
      : null

  useEffect(() => {
    if (!cwd) {
      return
    }
    let active = true
    void window.api.roan.getDiff({ cwd, ref: refName, repo, fetch: true }).then(
      (result) => {
        if (active) {
          setDiff(result)
        }
      },
      () => {
        if (active) {
          setDiff({ ok: false, error: '读取 Diff 失败，请刷新' })
        }
      }
    )
    return () => {
      active = false
    }
  }, [cwd, refName, repo, refresh])

  const preview: RoanMergeInput | null =
    diff?.ok &&
    diff.fetched &&
    diff.targetSha &&
    diff.headSha &&
    COMMIT_SHA.test(diff.targetSha) &&
    COMMIT_SHA.test(diff.headSha) &&
    repo &&
    diff.currentBranch &&
    diff.files?.length &&
    cwd
      ? {
          cwd,
          ref: refName,
          repo,
          targetSha: diff.targetSha,
          headSha: diff.headSha,
          currentBranch: diff.currentBranch
        }
      : null

  function reload(): void {
    setDiff(null)
    setRefresh((count) => count + 1)
  }

  async function mergeToCurrent(): Promise<void> {
    if (!preview || mergeBusy) {
      return
    }
    setMergeBusy(true)
    setMergeMessage(null)
    try {
      const result = await window.api.roan.mergeRef(preview)
      setMergeMessage(
        result.ok
          ? `已合并 ${refName} 到 ${preview.currentBranch}（未推送）`
          : result.error || (result.conflict ? '合并冲突，请手动解决' : '合并失败，请检查工作区')
      )
    } catch {
      setMergeMessage('无法确认合并结果，请检查工作区')
    }
    setMergeBusy(false)
    reload()
  }

  const currentFile: RoanDiffFile | null = useMemo(() => {
    if (!diff?.files) {
      return null
    }
    return diff.files.find((f) => f.path === activeFile) ?? diff.files[0] ?? null
  }, [diff, activeFile])

  const commentsByKey = useMemo(() => {
    const map = new Map<string, RoanLineComment[]>()
    for (const c of comments) {
      const k = commentKey(c.file, c.side, c.line)
      const arr = map.get(k) ?? []
      arr.push(c)
      map.set(k, arr)
    }
    return map
  }, [comments])

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-xs font-semibold text-foreground">
            Diff 预览{' '}
            <span className="font-mono text-[11px] text-muted-foreground">{label || refName}</span>
          </div>
          <div className="text-[11px] text-muted-foreground">
            {diff?.currentBranch ? `当前分支 ${diff.currentBranch}` : '当前分支未知'}
            {diff?.mergeBase ? ` · merge-base ${diff.mergeBase.slice(0, 8)}` : ''}
            {diff?.targetSha ? ` · 结果提交 ${diff.targetSha.slice(0, 8)}` : ''}
          </div>
        </div>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={loading || mergeBusy || review.saving || !!draft || !cwd}
          onClick={() => {
            setMergeMessage(null)
            reload()
          }}
        >
          {loading ? '拉取中…' : '刷新'}
        </Button>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={
            !diff?.ok || !diff.fetched || mergeBusy || review.saving || !!draft || !comments.length
          }
          onClick={review.sendComments}
        >
          评论发回继续任务{comments.length > 0 ? ` (${comments.length})` : ''}
        </Button>
        <Button
          type="button"
          size="xs"
          disabled={mergeBusy || review.saving || !!draft || !preview}
          onClick={() => void mergeToCurrent()}
        >
          {mergeBusy ? '合并中…' : '合并到当前分支'}
        </Button>
        <Button type="button" size="xs" variant="ghost" onClick={() => roanUi.closeDiff()}>
          关闭
        </Button>
      </div>

      {!repo && diff?.ok ? (
        <div className="text-xs text-muted-foreground">
          任务缺少仓库信息，无法核对远端，仅允许预览。
        </div>
      ) : null}
      {review.error ? (
        <div className="text-xs text-destructive">
          {review.error}
          {review.retryLoad ? (
            <Button type="button" variant="ghost" size="xs" onClick={review.retryLoad}>
              重新读取
            </Button>
          ) : null}
        </div>
      ) : null}
      {mergeMessage ? (
        <div className="rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-foreground">
          {mergeMessage}
        </div>
      ) : null}
      {error ? <div className="text-xs text-destructive">{error}</div> : null}

      {diff?.ok && diff.fetched && diff.files && diff.files.length === 0 ? (
        <div className="flex flex-1 items-center justify-center text-xs text-muted-foreground">
          当前分支与 {refName} 没有差异
        </div>
      ) : null}

      {diff?.ok && diff.fetched && diff.files && diff.files.length > 0 ? (
        <div className="grid min-h-0 flex-1 grid-cols-[minmax(200px,260px)_minmax(0,1fr)] gap-3 overflow-hidden">
          <div className="min-h-0 overflow-auto rounded-lg border border-border">
            {diff.files.map((f) => (
              <button
                key={f.path}
                type="button"
                onClick={() => setActiveFile(f.path)}
                className={`flex w-full items-center gap-2 border-b border-border/60 px-2.5 py-1.5 text-left text-[11px] hover:bg-accent ${
                  currentFile?.path === f.path ? 'bg-accent' : ''
                }`}
              >
                <span className="min-w-0 flex-1 truncate font-mono text-foreground">{f.path}</span>
                <span className="shrink-0 text-status-success">+{f.additions}</span>
                <span className="shrink-0 text-destructive">-{f.deletions}</span>
              </button>
            ))}
          </div>

          <div className="min-h-0 overflow-auto rounded-lg border border-border">
            {currentFile ? (
              <div className="font-mono text-[11px] leading-5">
                <div className="sticky top-0 z-10 border-b border-border bg-background px-3 py-1.5 font-sans text-xs font-medium text-foreground">
                  {currentFile.path}{' '}
                  <span className="text-muted-foreground">({currentFile.status})</span>
                </div>
                {currentFile.binary ? (
                  <div className="px-3 py-4 text-muted-foreground">
                    二进制文件，无法显示逐行差异
                  </div>
                ) : (
                  currentFile.hunks.map((hunk, hi) => (
                    <div key={hi}>
                      <div className="bg-muted/70 px-3 py-0.5 text-muted-foreground">
                        {hunk.header}
                      </div>
                      {hunk.lines.map((line, li) => (
                        <DiffLineRow
                          key={li}
                          disabled={!review.ready || review.saving || mergeBusy}
                          file={currentFile.path}
                          line={line}
                          comments={commentsByKey.get(
                            commentKey(
                              currentFile.path,
                              line.type === 'del' ? 'old' : 'new',
                              (line.type === 'del' ? line.oldLine : line.newLine) ?? 0
                            )
                          )}
                          draft={
                            draft &&
                            draft.file === currentFile.path &&
                            draft.line === (line.type === 'del' ? line.oldLine : line.newLine) &&
                            draft.side === (line.type === 'del' ? 'old' : 'new')
                              ? draft
                              : null
                          }
                          onStartDraft={(side, ln) =>
                            !draft && setDraft({ file: currentFile.path, side, line: ln, text: '' })
                          }
                          onDraftChange={(text) => setDraft((d) => (d ? { ...d, text } : d))}
                          onDraftSave={saveDraft}
                          onDraftCancel={() => setDraft(null)}
                          onRemoveComment={removeComment}
                        />
                      ))}
                    </div>
                  ))
                )}
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  )
}
