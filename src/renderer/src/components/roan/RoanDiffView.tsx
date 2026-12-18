import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useActiveWorktree } from '@/store/workspaces/selection/use-selected-worktree'
import type {
  RoanDiffFile,
  RoanDiffLine,
  RoanDiffResponse,
  RoanLineComment
} from '../../../../shared/roan/types'
import { roanUi } from './roan-ui-state'

function commentKey(file: string, side: 'new' | 'old', line: number): string {
  return `${file}::${side}::${line}`
}

/** Diff 预览：本地拉取任务分支/提交，逐行评论，一键作为继续任务发回，或本地合并到当前分支（不自动 push）。 */
export function RoanDiffView({
  taskId,
  refName,
  label
}: {
  taskId: string
  refName: string
  label?: string
}): React.JSX.Element {
  const activeWorktree = useActiveWorktree()
  const cwd = activeWorktree?.path ?? null
  const [diff, setDiff] = useState<RoanDiffResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [activeFile, setActiveFile] = useState<string | null>(null)
  const [comments, setComments] = useState<RoanLineComment[]>([])
  const [draft, setDraft] = useState<{ file: string; side: 'new' | 'old'; line: number; text: string } | null>(null)
  const [mergeBusy, setMergeBusy] = useState(false)
  const [mergeMessage, setMergeMessage] = useState<string | null>(null)
  const commentsRef = useRef<RoanLineComment[]>([])

  const loadDiff = useCallback(async () => {
    if (!cwd) {
      setLoading(false)
      setError('请先打开一个本地 Git 工作区，再查看 Diff')
      return
    }
    setLoading(true)
    setError(null)
    try {
      const res = await window.api.roan.getDiff({ cwd, ref: refName, fetch: true })
      setDiff(res)
      if (!res.ok) {
        setError(res.error || res.errorCode || '读取 Diff 失败')
      } else if (res.files && res.files.length > 0) {
        setActiveFile((prev) => prev ?? res.files![0].path)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [cwd, refName])

  useEffect(() => {
    void loadDiff()
  }, [loadDiff])

  useEffect(() => {
    let alive = true
    void window.api.roan.getComments().then((list) => {
      if (alive) {
        commentsRef.current = list
        setComments(list)
      }
    })
    return () => {
      alive = false
    }
  }, [])

  const persist = useCallback(async (next: RoanLineComment[]) => {
    commentsRef.current = next
    setComments(next)
    const res = await window.api.roan.setComments(next)
    if (!res.ok) {
      toast.error(res.errorMsg || '保存评论失败')
    }
  }, [])

  const saveDraft = useCallback(() => {
    if (!draft || !draft.text.trim()) return
    const next = [
      ...commentsRef.current,
      {
        id: `c_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
        file: draft.file,
        line: draft.line,
        side: draft.side,
        text: draft.text.trim(),
        createdAt: new Date().toISOString()
      }
    ]
    void persist(next)
    setDraft(null)
  }, [draft, persist])

  const removeComment = useCallback(
    (id: string) => {
      void persist(commentsRef.current.filter((c) => c.id !== id))
    },
    [persist]
  )

  const sendCommentsAsContinueTask = useCallback(() => {
    const relevant = comments
    if (relevant.length === 0) {
      return
    }
    const lines = relevant.map((c) => `- ${c.file}:${c.line}（${c.side === 'old' ? '删除行' : '新增行'}）：${c.text}`)
    const prompt = ['请根据以下逐行评审意见继续修改：', ...lines].join('\n')
    roanUi.closeDiff()
    roanUi.openNewTask({
      continueFrom: taskId,
      title: `继续：处理 ${relevant.length} 条评审意见`,
      prompt
    })
  }, [comments, taskId])

  const mergeToCurrent = useCallback(async () => {
    if (!cwd || mergeBusy) return
    setMergeBusy(true)
    setMergeMessage(null)
    try {
      const res = await window.api.roan.mergeRef({ cwd, ref: refName })
      if (res.ok) {
        setMergeMessage(`已合并 ${refName} 到当前分支（未 push）`)
        toast.success('已合并到当前分支', { description: '未自动 push，请按需手动推送' })
      } else if (res.conflict) {
        setMergeMessage(`合并冲突：${res.error || '请手动解决冲突后继续'}`)
        toast.error('合并冲突', { description: res.error || '请手动解决冲突' })
      } else {
        setMergeMessage(res.error || '合并失败')
        toast.error('合并失败', { description: res.error || '' })
      }
    } catch (err) {
      setMergeMessage(err instanceof Error ? err.message : String(err))
    } finally {
      setMergeBusy(false)
    }
  }, [cwd, refName, mergeBusy])

  const currentFile: RoanDiffFile | null = useMemo(() => {
    if (!diff?.files) return null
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
            Diff 预览 <span className="font-mono text-[11px] text-muted-foreground">{label || refName}</span>
          </div>
          <div className="text-[11px] text-muted-foreground">
            {diff?.currentBranch ? `当前分支 ${diff.currentBranch}` : '当前分支未知'}
            {diff?.mergeBase ? ` · merge-base ${diff.mergeBase.slice(0, 8)}` : ''}
            {diff?.fetched === false && diff.fetchError ? ` · 拉取失败：${diff.fetchError}` : ''}
          </div>
        </div>
        <Button type="button" size="xs" variant="outline" disabled={loading} onClick={() => void loadDiff()}>
          {loading ? '拉取中…' : '刷新'}
        </Button>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={comments.length === 0}
          onClick={sendCommentsAsContinueTask}
        >
          评论发回继续任务{comments.length > 0 ? ` (${comments.length})` : ''}
        </Button>
        <Button type="button" size="xs" disabled={mergeBusy || !cwd} onClick={() => void mergeToCurrent()}>
          {mergeBusy ? '合并中…' : '合并到当前分支'}
        </Button>
        <Button type="button" size="xs" variant="ghost" onClick={() => roanUi.closeDiff()}>
          关闭
        </Button>
      </div>

      {mergeMessage ? (
        <div className="rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-foreground">
          {mergeMessage}
        </div>
      ) : null}
      {error ? <div className="text-xs text-destructive">{error}</div> : null}

      {diff?.ok && diff.files && diff.files.length === 0 ? (
        <div className="flex flex-1 items-center justify-center text-xs text-muted-foreground">
          当前分支与 {refName} 没有差异
        </div>
      ) : null}

      {diff?.ok && diff.files && diff.files.length > 0 ? (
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
                <span className="shrink-0 text-emerald-600 dark:text-emerald-400">+{f.additions}</span>
                <span className="shrink-0 text-destructive">-{f.deletions}</span>
              </button>
            ))}
          </div>

          <div className="min-h-0 overflow-auto rounded-lg border border-border">
            {currentFile ? (
              <div className="font-mono text-[11px] leading-5">
                <div className="sticky top-0 z-10 border-b border-border bg-background px-3 py-1.5 font-sans text-xs font-medium text-foreground">
                  {currentFile.path} <span className="text-muted-foreground">({currentFile.status})</span>
                </div>
                {currentFile.binary ? (
                  <div className="px-3 py-4 text-muted-foreground">二进制文件，无法显示逐行差异</div>
                ) : (
                  currentFile.hunks.map((hunk, hi) => (
                    <div key={hi}>
                      <div className="bg-muted/70 px-3 py-0.5 text-muted-foreground">{hunk.header}</div>
                      {hunk.lines.map((line, li) => (
                        <DiffLineRow
                          key={li}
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
                          onStartDraft={(side, ln) => setDraft({ file: currentFile.path, side, line: ln, text: '' })}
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

function DiffLineRow({
  file,
  line,
  comments,
  draft,
  onStartDraft,
  onDraftChange,
  onDraftSave,
  onDraftCancel,
  onRemoveComment
}: {
  file: string
  line: RoanDiffLine
  comments: RoanLineComment[] | undefined
  draft: { file: string; side: 'new' | 'old'; line: number; text: string } | null
  onStartDraft: (side: 'new' | 'old', line: number) => void
  onDraftChange: (text: string) => void
  onDraftSave: () => void
  onDraftCancel: () => void
  onRemoveComment: (id: string) => void
}): React.JSX.Element {
  const side: 'new' | 'old' = line.type === 'del' ? 'old' : 'new'
  const lineNo = (side === 'old' ? line.oldLine : line.newLine) ?? 0
  const bg =
    line.type === 'add'
      ? 'bg-emerald-500/10'
      : line.type === 'del'
        ? 'bg-destructive/10'
        : ''
  const prefix = line.type === 'add' ? '+' : line.type === 'del' ? '-' : ' '
  return (
    <div className="group">
      <div className={`flex items-start ${bg}`}>
        <span className="w-10 shrink-0 select-none px-1 text-right text-muted-foreground/60">
          {line.oldLine ?? ''}
        </span>
        <span className="w-10 shrink-0 select-none px-1 text-right text-muted-foreground/60">
          {line.newLine ?? ''}
        </span>
        <span className="w-4 shrink-0 select-none text-muted-foreground">{prefix}</span>
        <span className="min-w-0 flex-1 whitespace-pre-wrap break-all text-foreground">{line.text}</span>
        {lineNo > 0 ? (
          <button
            type="button"
            className="mr-2 shrink-0 rounded px-1 text-[10px] text-muted-foreground opacity-0 hover:bg-accent group-hover:opacity-100"
            title={`在 ${file}:${lineNo} 添加评论`}
            onClick={() => onStartDraft(side, lineNo)}
          >
            ＋评论
          </button>
        ) : null}
      </div>
      {comments?.map((c) => (
        <div
          key={c.id}
          className="mx-2 my-1 rounded-md border border-primary/30 bg-primary/5 px-2 py-1 font-sans text-[11px] text-foreground"
        >
          <span className="mr-1 font-semibold text-primary">评论</span>
          <span className="break-all">{c.text}</span>
          <button
            type="button"
            className="ml-2 text-[10px] text-muted-foreground hover:text-destructive"
            onClick={() => onRemoveComment(c.id)}
          >
            删除
          </button>
        </div>
      ))}
      {draft ? (
        <div className="mx-2 my-1 space-y-1 rounded-md border border-border bg-background p-2 font-sans">
          <Textarea
            autoFocus
            rows={2}
            placeholder={`对 ${file}:${draft.line} 的评审意见`}
            value={draft.text}
            onChange={(e) => onDraftChange(e.target.value)}
          />
          <div className="flex justify-end gap-1">
            <Button type="button" size="xs" variant="ghost" onClick={onDraftCancel}>
              取消
            </Button>
            <Button type="button" size="xs" disabled={!draft.text.trim()} onClick={onDraftSave}>
              保存评论
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  )
}
