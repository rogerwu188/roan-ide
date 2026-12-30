import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  parseGitHubRepoUrl,
  type GitHubRepoAddress,
  type RepoSlug
} from '../../../../../shared/github/repositories/links'
import type { RepoOption } from '../name-field/smart-workspace-name-field-model'
import { findRepoForAddress } from './find-repo-for-address'

type RepoAddressMatch = { cloneUrl: string; repo: RepoOption | null }

export type RepoAddressNoticeState = { address: GitHubRepoAddress; repo: RepoOption | null }

/** Offer to switch to, or clone, a repository whose address is all the task field holds. */
export function useRepoAddressNotice({
  name,
  onNameValueChange,
  repos,
  selectedRepo,
  canSwitch,
  canClone
}: {
  name: string
  onNameValueChange: (value: string) => void
  repos: readonly RepoOption[]
  selectedRepo: RepoOption | null | undefined
  canSwitch: boolean
  canClone: boolean
}): {
  notice: RepoAddressNoticeState | null
  pending: boolean
  changeName: (value: string) => void
  keepAsTask: () => void
  markCloneRequested: () => void
} {
  const address = useMemo(() => (canSwitch ? parseGitHubRepoUrl(name) : null), [canSwitch, name])
  const cloneUrl = address?.cloneUrl ?? null
  const [match, setMatch] = useState<RepoAddressMatch | null>(null)
  const [dismissedUrl, setDismissedUrl] = useState<string | null>(null)
  const requestedCloneUrlRef = useRef<string | null>(null)
  const slugCacheRef = useRef(new Map<string, RepoSlug>())

  useEffect(() => {
    if (!address) {
      setMatch(null)
      return
    }
    let stale = false
    void findRepoForAddress(repos, selectedRepo, address.slug, slugCacheRef.current).then(
      (repo) => {
        if (!stale) {
          setMatch({ cloneUrl: address.cloneUrl, repo })
        }
      }
    )
    return () => {
      stale = true
    }
  }, [address, repos, selectedRepo])

  const current = match !== null && match.cloneUrl === cloneUrl ? match : null
  const isSelected = Boolean(current?.repo && current.repo.id === selectedRepo?.id)

  // Once the cloned project is selected, its address is no longer the task.
  useEffect(() => {
    if (isSelected && cloneUrl !== null && requestedCloneUrlRef.current === cloneUrl) {
      requestedCloneUrlRef.current = null
      onNameValueChange('')
    }
  }, [cloneUrl, isSelected, onNameValueChange])

  const changeName = useCallback(
    (value: string): void => {
      const pasted = parseGitHubRepoUrl(value)
      // A pasted token must never reach the field, the task or a log.
      onNameValueChange(pasted?.hadCredentials ? pasted.cloneUrl : value)
    },
    [onNameValueChange]
  )
  const dismissed = cloneUrl !== null && dismissedUrl === cloneUrl
  const notice =
    address && current && !dismissed && !isSelected && (current.repo || canClone)
      ? { address, repo: current.repo }
      : null
  return {
    notice,
    pending: address !== null && current === null && !dismissed,
    changeName,
    keepAsTask: () => setDismissedUrl(cloneUrl),
    markCloneRequested: () => {
      requestedCloneUrlRef.current = cloneUrl
    }
  }
}
