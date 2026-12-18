import { observeLinearIssueRead } from '@/store/slices/linear/linear-issue-read-lifecycle'
import type { TaskPageLinearListEffectsModel } from './use-task-page-linear-list-effects'
import { useEffect } from 'react'
import {
  readLinkedLinearIssuesWithLimit,
  filterLinearIssuesForInRoanWorkspace
} from '@/components/task-page/linear/issues/task-page-linear-in-roan-issues'
import type { LinearIssue } from '../../../../../../shared/linear/issue-types'
import { translate } from '@/i18n/i18n'

function isCurrentLinearRequest(
  requestRef: React.RefObject<{ signature: string; nonce: number } | null>,
  signature: string,
  nonce: number
): boolean {
  return requestRef.current?.signature === signature && requestRef.current?.nonce === nonce
}

export function useTaskPageLinearInRoanEffects(model: TaskPageLinearListEffectsModel) {
  const {
    fetchLinearIssue,
    refreshLinearIssue,
    linearConnected,
    selectedLinearWorkspaceId,
    taskSource,
    linearTaskSourceContext,
    taskResumeApplied,
    linearMode,
    setLinearIssues,
    linearIssueResult: { read: consumeLinearRead, setLoading: finishLinearLoading },
    setLinearIssuesHasMore,
    setLinearLoading,
    setLinearError,
    linearRefreshNonce,
    lastLinearRequestRef,
    inRoanLinkedLinearRefsSignature,
    inRoanLinkedLinearRefsRef
  } = model
  // Why: Has Worktree loads Linear tickets linked on local worktrees, not a Linear list/search query.
  useEffect(() => {
    if (!taskResumeApplied) {
      return
    }
    if (taskSource !== 'linear' || linearMode !== 'in-roan' || !linearConnected) {
      return
    }
    let cancelled = false
    const linkedRefs = inRoanLinkedLinearRefsRef.current
    const requestSignature = `in-roan::${selectedLinearWorkspaceId ?? 'default'}::${inRoanLinkedLinearRefsSignature}`
    const previousRequest = lastLinearRequestRef.current
    const isNewSignature = previousRequest?.signature !== requestSignature
    const forceRefresh = linearRefreshNonce > 0 && previousRequest?.nonce !== linearRefreshNonce
    lastLinearRequestRef.current = {
      nonce: linearRefreshNonce,
      signature: requestSignature
    }
    setLinearIssuesHasMore(false)
    setLinearError(null)
    if (linkedRefs.length === 0) {
      setLinearIssues([])
      setLinearLoading(false)
      return () => {
        cancelled = true
      }
    }
    if (isNewSignature) {
      setLinearIssues([])
    }
    setLinearLoading(true)
    const read = readLinkedLinearIssuesWithLimit(linkedRefs, (ref) => {
      const fetch = forceRefresh ? refreshLinearIssue : fetchLinearIssue
      return fetch(ref.identifier, ref.workspaceId ?? selectedLinearWorkspaceId, {
        sourceContext: ref.sourceContext ?? linearTaskSourceContext
      })
    })
    const release = observeLinearIssueRead(
      read,
      () =>
        !cancelled &&
        isCurrentLinearRequest(lastLinearRequestRef, requestSignature, linearRefreshNonce),
      (lease, view) => {
        if (view.kind === 'abandoned') {
          if (!cancelled) {
            finishLinearLoading(false)
          }
          return
        }
        const results = view.data
        const loaded = results?.filter(Boolean).length ?? 0
        consumeLinearRead(lease, view, {
          ...(results
            ? {
                data: filterLinearIssuesForInRoanWorkspace(
                  results.filter((issue): issue is LinearIssue => issue !== null),
                  selectedLinearWorkspaceId
                )
              }
            : {}),
          ...(view.kind === 'data'
            ? {
                error:
                  loaded === 0
                    ? translate(
                        'auto.components.TaskPage.linearHasWorktreeLoadFailed',
                        'Unable to load Linear issues linked to an ROAN IDE workspace.'
                      )
                    : loaded === results?.length
                      ? null
                      : translate(
                          'auto.components.TaskPage.linearHasWorktreePartialLoadFailed',
                          'Some Linear issues linked to an ROAN IDE workspace could not be loaded. Refresh to try again.'
                        )
              }
            : {}),
          loading: view.kind === 'loading'
        })
      }
    )
    return () => {
      cancelled = true
      release()
    }
  }, [
    consumeLinearRead,
    finishLinearLoading,
    fetchLinearIssue,
    inRoanLinkedLinearRefsSignature,
    inRoanLinkedLinearRefsRef,
    lastLinearRequestRef,
    linearConnected,
    linearMode,
    linearRefreshNonce,
    linearTaskSourceContext,
    refreshLinearIssue,
    selectedLinearWorkspaceId,
    setLinearError,
    setLinearIssues,
    setLinearIssuesHasMore,
    setLinearLoading,
    taskResumeApplied,
    taskSource
  ])
  return model
}
export type TaskPageLinearInRoanEffectsModel = ReturnType<typeof useTaskPageLinearInRoanEffects>
