import { useEffect } from 'react'
import type { GitUpstreamStatus } from '../../../../../../shared/git/status/git-status-types'
import type { SourceControlWorktreeOperationState } from '../panel/use-worktree-operation-state'
import type { RoanRebaseMarker } from '../panel/worktree-operation-store'
import { roanRebaseMarkerIsRetired, roanRebaseMarkerMatches } from './roan-rebase-marker'

/** After ROAN IDE's own rebase, hide Pull/Sync/FF/Push while the branch still diverges from the same tip. */
export function useRoanRebaseMarker({
  branchName,
  operationStore,
  roanRebase,
  remoteStatus
}: {
  branchName: string
  operationStore: SourceControlWorktreeOperationState['operationStore']
  roanRebase: RoanRebaseMarker | null
  remoteStatus: GitUpstreamStatus | undefined
}): boolean {
  const applies =
    roanRebase !== null && roanRebaseMarkerMatches(roanRebase, branchName, remoteStatus)
  const retired =
    roanRebase !== null && roanRebaseMarkerIsRetired(roanRebase, branchName, remoteStatus)
  // Readings right after the rebase are still pre-rebase ones; only a seen match arms mismatch retirement.
  const promote = applies && roanRebase?.state === 'done'
  const matchedBehind = remoteStatus?.behind
  useEffect(() => {
    const current = operationStore.getState().roanRebase
    if (retired) {
      operationStore.setState({ roanRebase: null })
    } else if (promote && current) {
      operationStore.setState({
        roanRebase: { ...current, state: 'active', behind: matchedBehind }
      })
    }
  }, [matchedBehind, operationStore, promote, retired])
  return applies && !retired
}
