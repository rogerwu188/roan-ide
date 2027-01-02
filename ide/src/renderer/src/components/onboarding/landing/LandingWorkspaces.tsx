import { useState } from 'react'
import { FolderClock, GitBranchPlus } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { getWorktreeVisitTimestamp } from '@/lib/workspace/activation/worktree-visit-recency'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { appStoreActions } from '@/store/actions'
import type { Worktree } from '../../../../../shared/worktree/types'

export function LandingWorkspaces({
  create,
  label
}: {
  create: (name: string) => void
  label: string
}): React.JSX.Element {
  const trees = useAppStoreKey('worktreesByRepo')
  const visits = useAppStoreKey('lastVisitedAtByWorktreeId')
  const repos = useAppStoreKey('repos')
  const recent = Object.values(trees)
    .flat()
    .filter(
      (w) =>
        !w.isArchived &&
        repos.some((r) => r.id === w.repoId) &&
        getWorktreeVisitTimestamp(visits, w)
    )
    .sort(
      (a, b) =>
        (getWorktreeVisitTimestamp(visits, b) ?? 0) - (getWorktreeVisitTimestamp(visits, a) ?? 0)
    )
    .slice(0, 3)
  return (
    <LandingWorkspaceList
      recent={recent}
      create={create}
      label={label}
      open={(w) => appStoreActions.setActiveWorktree(w.id, w.hostId)}
    />
  )
}

export function LandingWorkspaceList({
  recent,
  create,
  label,
  open
}: {
  recent: Worktree[]
  create: (name: string) => void
  label: string
  open: (w: Worktree) => void
}): React.JSX.Element {
  const [name, setName] = useState('')
  const t = useTranslate()
  const hint = t('threads.workspaceName', 'Workspace name')
  return (
    <div className="w-full space-y-3">
      {recent.length > 0 && (
        <div className="rounded-lg border p-2">
          <div className="px-2 pb-1 text-xs text-muted-foreground">
            {t('settings.unifiedSidebar.lastWorkspace', 'Last workspace')}
          </div>
          {recent.map((w) => (
            <button
              type="button"
              key={JSON.stringify([w.hostId, w.id])}
              onClick={() => open(w)}
              title={w.path}
              className="flex w-full items-center gap-2 rounded px-2 py-2 text-sm hover:bg-muted"
            >
              <FolderClock className="size-4 shrink-0" />
              <span className="truncate">{w.displayName || w.branch}</span>
              <span className="ml-auto max-w-1/2 truncate text-xs text-muted-foreground">
                {w.path}
              </span>
            </button>
          ))}
        </div>
      )}
      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault()
          create(name.trim())
        }}
      >
        <input
          aria-label={hint}
          placeholder={hint}
          value={name}
          onChange={(e) => setName(e.target.value)}
          className="min-w-0 flex-1 rounded-md border bg-transparent px-3 py-2 text-sm"
        />
        <button
          type="submit"
          className="flex items-center gap-2 rounded-md bg-primary px-3 py-2 text-sm text-primary-foreground"
        >
          <GitBranchPlus className="size-4" />
          {label}
        </button>
      </form>
    </div>
  )
}
