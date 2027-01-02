import {
  type RuntimeFileListState,
  useCombinedListing,
  NO_LISTING,
  cleanRuntimeFileListError
} from './quick-open-listing-state'
export { type RuntimeFileListState, cleanRuntimeFileListError } from './quick-open-listing-state'
import {
  isRemoteFileListingNearByteLimit,
  useCappedListingHostSearch
} from './quick-open-host-search'
import { workspaceFileRoot } from '@/lib/files/search/workspace-file-root'
import { getRuntimeFileListTarget, useKeyedExcludeRequest } from './quick-open-file-list-target'

import {
  mergeQuickOpenRecentCandidates,
  clearQuickOpenRecentCache,
  useQuickOpenRecentCache
} from './quick-open-recent-validation'
import { useEffect, useMemo, useRef, useState } from 'react'

import { createNonSecureContextUuid as createBrowserUuid } from '../../../../../shared/identifiers/non-secure-context-uuid'
import { isQuickOpenRemoteQueryTooLarge } from '../../../../../shared/quick-open/quick-open-path-search'
import { QUICK_OPEN_LISTING_MAX_RESULTS } from '../../../../../shared/quick-open/quick-open-listing-limits'
import {
  cancelRuntimeFileList,
  listRuntimeFiles,
  searchRuntimeFilePaths
} from '@/runtime/files/search/runtime-file-search-client'
import { debounceRuntimeFileRequest } from '@/runtime/files/runtime-file-request-debounce'
import { splitFileNameFilterTokens } from '../../../../../shared/file-listing/file-name-filter-tokens'
import {
  nextCappedLocalListing,
  type CappedLocalListing
} from '@/components/file-actions/quick-open/quick-open-capped-local-listing'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useFileListWorktree } from '@/store/workspaces/selection/use-selected-worktree'
import { useWorktreesForRepo } from '@/store/slices/worktrees/listing/use-worktree-catalog'
import type { FileExplorerOperationOwner } from '@/components/right-sidebar/file-explorer/tree/file-explorer-types'
import {
  getFileExplorerOwnerUnresolvedMessage,
  getFileExplorerOperationRoute,
  useFileListOperationOwner
} from '@/components/right-sidebar/file-explorer/navigation/file-explorer-operation-owner'
import { runtimeTargetForOwnerEnvironment } from '@/runtime/rpc/targets/runtime-client-target'

export function useRuntimeFileListForWorktree({
  enabled,
  worktreeId,
  query,
  hostFilterWhenCapped = false,
  searchWhenCapped = false,
  recentPaths
}: {
  enabled: boolean
  worktreeId: string | null
  query?: string
  recentPaths?: readonly string[]
  /** When a local listing hits its cap, re-list with `query` applied as the Explorer name filter on the host. */
  hostFilterWhenCapped?: boolean
  searchWhenCapped?: boolean
}): RuntimeFileListState {
  // Why: folder workspaces live in the known-worktree catalog, not worktreesByRepo.
  const worktree = useFileListWorktree(worktreeId)
  const worktreePath = workspaceFileRoot(worktree)
  const repoWorktrees = useWorktreesForRepo(worktree?.repoId ?? null)
  const [listing, setListing] = useState(NO_LISTING)
  const [loadingRequest, setLoadingRequest] = useState({ requestKey: '', loading: false })
  const [loadError, setLoadError] = useState<string | null>(null)
  const [cappedLocalListing, setCappedLocalListing] = useState<CappedLocalListing | null>(null)
  const [listedOperationOwner, setListedOperationOwner] = useState<FileExplorerOperationOwner>({
    kind: 'unresolved'
  })

  const target = useMemo(
    () => getRuntimeFileListTarget(worktreeId, worktreePath, repoWorktrees),
    [repoWorktrees, worktreeId, worktreePath]
  )
  const excludeRequest = useKeyedExcludeRequest(target.excludeRequest)

  const operationOwner = useFileListOperationOwner(worktreeId)
  const operationOwnerKey = JSON.stringify(operationOwner)
  const operationOwnerRef = useRef(operationOwner)
  operationOwnerRef.current = operationOwner
  const operationRoute = getFileExplorerOperationRoute(operationOwner)
  const operationRouteAvailable = operationRoute !== null
  const connectionId = operationRoute?.connectionId
  const runtimeEnvironmentId =
    operationOwner.kind === 'runtime' ? operationOwner.environmentId : null
  const activeTargetStatus = useAppStoreKey('sshConnectionStates', (sshConnectionStates) =>
    connectionId ? sshConnectionStates.get(connectionId)?.status : undefined
  )
  const connectionPending =
    activeTargetStatus === 'connecting' ||
    activeTargetStatus === 'deploying-relay' ||
    activeTargetStatus === 'reconnecting'
  const remoteHost = runtimeEnvironmentId !== null || connectionId !== undefined
  const usesRuntimePathSearch = !searchWhenCapped && remoteHost && query !== undefined
  const remoteQuery = usesRuntimePathSearch ? query.trim() : ''
  const remoteQueryTooLarge = usesRuntimePathSearch && isQuickOpenRemoteQueryTooLarge(remoteQuery)
  const includeIgnored = useAppStoreKey(
    'settings',
    (settings) => settings?.showGitIgnoredFiles ?? true
  )
  const followSymlinks = useAppStoreKey(
    'settings',
    (settings) => settings?.followSymlinkedDirectories ?? false
  )
  const recentKey = JSON.stringify(recentPaths ?? [])
  const listingKey = `${worktreePath ?? ''}\n${operationOwnerKey}\n${excludeRequest.key}\n${includeIgnored}\n${followSymlinks}\n${activeTargetStatus ?? ''}`
  // Why: a capped listing can omit matches, so only then pay for a host scan per query.
  const hostNameFilter =
    hostFilterWhenCapped &&
    runtimeEnvironmentId === null &&
    connectionId === undefined &&
    cappedLocalListing?.key === listingKey &&
    !cappedLocalListing.hostFilterFailed
      ? splitFileNameFilterTokens(query ?? '').join(' ')
      : ''
  const eligibilityKey = `${listingKey}\n${recentKey}`
  const eligibleRecentCache = useQuickOpenRecentCache(enabled, eligibilityKey)
  const requestKey = `${listingKey}\n${recentKey}${usesRuntimePathSearch ? `\n${remoteQuery}` : ''}${hostNameFilter ? `\nname-filter\n${hostNameFilter}` : ''}`
  // Hide results immediately on request-key changes, before passive effects start the replacement request.
  const currentListing = listing.requestKey === requestKey ? listing : NO_LISTING
  const startsRequest =
    enabled &&
    target.canList &&
    operationRouteAvailable &&
    !(usesRuntimePathSearch && remoteQueryTooLarge)
  // In the same render/effect gap, report upcoming-request loading instead of a false no-results state.
  const loading = loadingRequest.requestKey === requestKey ? loadingRequest.loading : startsRequest

  useEffect(() => {
    if (!enabled) {
      setCappedLocalListing(null)
      setLoadingRequest({ requestKey, loading: false })
      setListedOperationOwner({ kind: 'unresolved' })
      return
    }

    if (!target.canList || !worktreeId || !worktreePath || !operationRouteAvailable) {
      setListing(NO_LISTING)
      setListedOperationOwner({ kind: 'unresolved' })
      setLoadError(!operationRouteAvailable ? getFileExplorerOwnerUnresolvedMessage() : null)
      setLoadingRequest({ requestKey, loading: false })
      return
    }

    let cancelled = false
    setLoadError(null)

    if (usesRuntimePathSearch && remoteQueryTooLarge) {
      setListing(NO_LISTING)
      setLoadingRequest({ requestKey, loading: false })
      setListedOperationOwner(operationOwnerRef.current)
      return
    }

    setLoadingRequest({ requestKey, loading: true })

    const excludePaths = excludeRequest.paths.length > 0 ? excludeRequest.paths : undefined
    const requestToken = createBrowserUuid()
    const requestAbortController = new AbortController()
    const requestOperationOwner = operationOwnerRef.current
    const requestContext = {
      target: runtimeTargetForOwnerEnvironment(runtimeEnvironmentId),
      worktreeId,
      worktreePath,
      connectionId
    }

    const listFiles = (nameFilter?: string) =>
      listRuntimeFiles(requestContext, {
        includeIgnored,
        ...(includeIgnored === false ? { allowLegacyIncludeIgnored: true } : {}),
        followSymlinks,
        rootPath: worktreePath,
        excludePaths,
        requestToken,
        maxResults: QUICK_OPEN_LISTING_MAX_RESULTS,
        ...(nameFilter ? { nameFilter } : {}),
        signal: requestAbortController.signal
      }).then((files) => ({
        // A full caller-capped page may have more paths; surface possible truncation instead of silently calling it complete (#12547).
        files,
        truncated:
          files.length >= QUICK_OPEN_LISTING_MAX_RESULTS ||
          (searchWhenCapped && remoteHost && isRemoteFileListingNearByteLimit(files))
      }))
    const request =
      usesRuntimePathSearch && remoteQuery.length > 0
        ? debounceRuntimeFileRequest(120, requestAbortController.signal, () =>
            searchRuntimeFilePaths(requestContext, {
              includeIgnored,
              ...(includeIgnored === false ? { allowLegacyIncludeIgnored: true } : {}),
              followSymlinks,
              query: remoteQuery,
              limit: 32,
              excludePaths,
              ...(connectionId ? { requestToken } : {}),
              signal: requestAbortController.signal
            })
          )
        : hostNameFilter
          ? debounceRuntimeFileRequest(120, requestAbortController.signal, () =>
              listFiles(hostNameFilter)
            )
          : listFiles()

    void request
      .then((result) => {
        if (cancelled) {
          return
        }
        const publish = (next: typeof result & { recentError?: string }): void => {
          if (!cancelled) {
            setListing({ requestKey, ...next })
            setListedOperationOwner(requestOperationOwner)
          }
        }
        publish(result)
        setLoadingRequest({ requestKey, loading: false })
        if (!usesRuntimePathSearch && !hostNameFilter) {
          setCappedLocalListing((current) =>
            nextCappedLocalListing(current, listingKey, result.truncated)
          )
        }
        return mergeQuickOpenRecentCandidates({
          result,
          completeInventory:
            !result.truncated &&
            !hostNameFilter &&
            (!usesRuntimePathSearch || remoteQuery.length === 0),
          candidatePaths: JSON.parse(recentKey),
          cache: eligibleRecentCache,
          key: eligibilityKey,
          context: requestContext,
          options: {
            rootPath: worktreePath,
            includeIgnored,
            ...(includeIgnored === false ? { allowLegacyIncludeIgnored: true } : {}),
            followSymlinks,
            excludePaths
          },
          cancelled: () => cancelled
        }).then((merged) => {
          if (merged) {
            publish(merged)
          }
        })
      })
      .catch((error) => {
        if (!cancelled) {
          setLoadingRequest({ requestKey, loading: false })
        }
        if (!cancelled && hostNameFilter) {
          // Why: a failed host scan falls back to filtering the capped listing, not an error.
          setCappedLocalListing((current) => current && { ...current, hostFilterFailed: true })
        } else if (!cancelled) {
          setListing(NO_LISTING)
          setLoadError(cleanRuntimeFileListError(error))
        }
      })

    return () => {
      cancelled = true
      requestAbortController.abort()
      // Abort host/relay scans on close/workspace switch; abandoned SSH scans would starve filesystem RPCs past their 30s timeout (#7721).
      clearQuickOpenRecentCache(eligibleRecentCache, true)
      cancelRuntimeFileList(requestContext, requestToken)
    }
  }, [
    enabled,
    eligibleRecentCache,
    recentKey,
    eligibilityKey,
    includeIgnored,
    followSymlinks,
    excludeRequest,
    connectionId,
    operationOwnerKey,
    operationRouteAvailable,
    requestKey,
    hostNameFilter,
    listingKey,
    runtimeEnvironmentId,
    target.canList,
    worktreeId,
    worktreePath,
    remoteQuery,
    remoteQueryTooLarge,
    usesRuntimePathSearch,
    remoteHost,
    searchWhenCapped
  ])

  const search =
    searchWhenCapped && startsRequest && !connectionPending && currentListing.truncated
      ? (query?.trim() ?? '')
      : ''
  const skipped = remoteHost && isQuickOpenRemoteQueryTooLarge(search)
  const host = useCappedListingHostSearch({
    query: skipped ? '' : search,
    listingKey: eligibilityKey,
    worktreeId,
    worktreePath: worktreePath ?? null,
    runtimeEnvironmentId,
    connectionId,
    includeIgnored,
    followSymlinks,
    excludePaths: excludeRequest.paths
  })
  return useCombinedListing(
    host,
    currentListing,
    loading || connectionPending,
    loadError,
    listedOperationOwner,
    skipped || (enabled && usesRuntimePathSearch && remoteQueryTooLarge)
  )
}
