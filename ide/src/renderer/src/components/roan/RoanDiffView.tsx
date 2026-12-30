import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { useTranslate } from '@/i18n/use-translate'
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
  const t = useTranslate()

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
    ? t('roan.openALocalGitWorkspaceToViewThe', 'Open a local Git workspace to view the diff')
    : diff && (!diff.ok || !diff.fetched)
      ? diff.error ||
        t(
          'roan.couldntFetchTheTaskBranchRefreshToRetry',
          'Couldn’t fetch the task branch. Refresh to retry.'
        )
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
          setDiff({
            ok: false,
            error: t('roan.couldntLoadDiffRefreshToRetry', 'Couldn’t load diff. Refresh to retry.')
          })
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
          ? t('roan.mergedIntoNotPushed', 'Merged {{value0}} into {{value1}} (not pushed)', {
              value0: refName,
              value1: preview.currentBranch
            })
          : result.error ||
              (result.conflict
                ? t('roan.mergeConflictResolveManually', 'Merge conflict. Resolve manually.')
                : t('roan.mergeFailedCheckTheWorkspace', 'Merge failed. Check the workspace.'))
      )
    } catch {
      setMergeMessage(
        t('roan.mergeResultUnknownCheckTheWorkspace', 'Merge result unknown. Check the workspace.')
      )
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
            {t('roan.diffPreview', 'Diff preview')}{' '}
            <span className="font-mono text-[11px] text-muted-foreground">{label || refName}</span>
          </div>
          <div className="text-[11px] text-muted-foreground">
            {diff?.currentBranch
              ? t('roan.currentBranch', 'Current branch {{value0}}', {
                  value0: diff.currentBranch
                })
              : t('roan.currentBranchUnknown', 'Current branch unknown')}
            {diff?.mergeBase
              ? t('roan.mergeBase', ' · Merge base {{commit}}', {
                  commit: diff.mergeBase.slice(0, 8)
                })
              : ''}
            {diff?.targetSha
              ? t('roan.resultCommit', ' · Result commit {{value0}}', {
                  value0: diff.targetSha.slice(0, 8)
                })
              : ''}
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
          {loading ? t('roan.fetching', 'Fetching…') : t('roan.refresh', 'Refresh')}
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
          {t('roan.continueTaskWithComments', 'Continue task with comments')}
          {comments.length > 0 ? ` (${uiNumberFormat().format(comments.length)})` : ''}
        </Button>
        <Button
          type="button"
          size="xs"
          disabled={mergeBusy || review.saving || !!draft || !preview}
          onClick={() => void mergeToCurrent()}
        >
          {mergeBusy
            ? t('roan.merging', 'Merging…')
            : t('roan.mergeIntoCurrentBranch', 'Merge into current branch')}
        </Button>
        <Button type="button" size="xs" variant="ghost" onClick={() => roanUi.closeDiff()}>
          {t('roan.close', 'Close')}
        </Button>
      </div>

      {!repo && diff?.ok ? (
        <div className="text-xs text-muted-foreground">
          {t(
            'roan.previewOnlyNoRepositoryDetailsToVerifyThe',
            'Preview only. No repository details to verify the remote.'
          )}
        </div>
      ) : null}
      {review.error ? (
        <div className="text-xs text-destructive">
          {review.error}
          {review.retryLoad ? (
            <Button type="button" variant="ghost" size="xs" onClick={review.retryLoad}>
              {t('roan.reload', 'Reload')}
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
          {t('roan.currentBranchAnd', 'Current branch and')} {refName}{' '}
          {t('roan.areIdentical', 'are identical')}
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
                    {t('roan.binaryFileLineDiffUnavailable', 'Binary file. Line diff unavailable.')}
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
