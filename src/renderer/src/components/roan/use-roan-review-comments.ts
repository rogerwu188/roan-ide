import { useEffect, useRef, useState } from 'react'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import type { RoanLineComment, RoanReviewScope } from '../../../../shared/roan/types'
import { roanUi } from './roan-ui-state'

export type ReviewDraft = Pick<RoanLineComment, 'file' | 'side' | 'line' | 'text'>

// The parent is keyed by review context. Ignore completion from an unmounted review.
export function useRoanReviewComments(scope: RoanReviewScope) {
  const [comments, setComments] = useState<RoanLineComment[]>([])
  const [draft, setDraft] = useState<ReviewDraft | null>(null)
  const [ready, setReady] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const pending = useRef(false)
  const [retry, setRetry] = useState(0)

  useEffect(() => {
    let active = true
    if (!scope.owner) {
      return
    }
    setError(null)
    void window.api.roan.getComments(scope).then(
      (list) => {
        if (active) {
          setComments(list)
          setReady(true)
        }
      },
      () => {
        if (active) {
          setError('评论读取失败，已暂停编辑以保护本地评论。')
        }
      }
    )
    return () => {
      active = false
    }
  }, [scope, retry])

  async function persist(next: RoanLineComment[], clearDraft: boolean): Promise<void> {
    if (!ready || pending.current) {
      return
    }
    pending.current = true
    setSaving(true)
    const result = await window.api.roan.setComments(scope, next).catch(() => ({ ok: false }))
    if (result.ok) {
      setComments(next)
      if (clearDraft) {
        setDraft(null)
      }
      setError(null)
    } else {
      setError('评论未保存，请确认当前账号和本地存储可用后重试。')
    }
    pending.current = false
    setSaving(false)
  }

  function saveDraft(): void {
    if (!draft?.text.trim()) {
      return
    }
    const comment = {
      ...draft,
      text: draft.text.trim(),
      id: createNonSecureContextUuid(),
      createdAt: new Date().toISOString()
    }
    void persist([...comments, comment], true)
  }

  function removeComment(id: string): void {
    void persist(
      comments.filter((comment) => comment.id !== id),
      false
    )
  }

  function sendComments(): void {
    if (!ready || saving || draft || !comments.length) {
      return
    }
    const lines = comments.map(
      (c) => `- ${c.file}:${c.line}（${c.side === 'old' ? '删除行' : '当前行'}）：${c.text}`
    )
    roanUi.closeDiff()
    roanUi.openNewTask({
      project: scope.project,
      continueFrom: scope.taskId,
      title: `继续：处理 ${comments.length} 条评审意见`,
      prompt: ['请根据以下逐行评审意见继续修改：', ...lines].join('\n')
    })
  }

  return {
    comments,
    draft,
    setDraft,
    ready,
    saving,
    saveDraft,
    removeComment,
    sendComments,
    error: scope.owner ? error : '无法确认账号邮箱，请重新网页授权后使用逐行评论。',
    retryLoad: !ready && scope.owner && error ? () => setRetry(retry + 1) : null
  }
}
