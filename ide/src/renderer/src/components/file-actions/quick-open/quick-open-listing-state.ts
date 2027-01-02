import { useMemo } from 'react'
import type { CappedListingHostSearch } from './quick-open-host-search'
import { unwrapIpcErrorMessage } from '@/runtime/errors/ipc-error'
import type { FileExplorerOperationOwner } from '@/components/right-sidebar/file-explorer/tree/file-explorer-types'
export type RuntimeFileListState = {
  files: string[]
  loading: boolean
  loadError: string | null
  recentError?: string | null
  truncated?: boolean
  operationOwner?: FileExplorerOperationOwner
  /** The host never listed this query (too large for a remote path search), so empty is not a miss. */
  querySkipped?: boolean
}

/** Files settled for one request key; local listings key without the query, so they answer every query. */
export type RuntimeFileListing = {
  requestKey: string
  files: string[]
  truncated: boolean
  recentError?: string | null
}

export const NO_LISTING: RuntimeFileListing = { requestKey: '', files: [], truncated: false }

export function cleanRuntimeFileListError(error: unknown): string {
  const raw = error instanceof Error ? error.message : String(error)
  // Main's typed refusals (WslDistroStoppedError: …) arrive with their class name; drop it too.
  return unwrapIpcErrorMessage(raw) ?? raw
}

export function useCombinedListing(
  host: CappedListingHostSearch,
  currentListing: RuntimeFileListing,
  loading: boolean,
  loadError: string | null,
  listedOperationOwner: FileExplorerOperationOwner | undefined,
  querySkipped: boolean
): RuntimeFileListState {
  const files = useMemo(
    () =>
      host.matches.length
        ? [...new Set([...currentListing.files, ...host.matches])]
        : currentListing.files,
    [currentListing.files, host.matches]
  )
  return {
    files,
    loading: loading || host.pending,
    loadError: loadError ?? host.error ?? null,
    truncated: host.truncated ?? currentListing.truncated,
    recentError: currentListing.recentError,
    operationOwner: listedOperationOwner,
    querySkipped
  }
}
