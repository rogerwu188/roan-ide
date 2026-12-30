import { useLayoutEffect } from 'react'
import {
  useActiveWorktreeId,
  useWorktreeById
} from '@/store/workspaces/selection/use-selected-worktree'
import { useAppStoreFieldsWhen } from '@/store/use-app-store-keys'
import { workspaceOwnerKeys } from '@/lib/workspace/ownership/worktree-runtime-owner-state'
import { workspaceIsProvenLocal } from '@/lib/workspace/ownership/recorded-workspace-owner'
import { getRoanAuthState } from './roan-auth-state'
import { getRoanProjectState, selectRoanProject, type RoanProjectState } from './roan-project-state'
import { getRoanUiState, roanUi, type RoanUiState } from './roan-ui-state'
import { poolEntryProject, type PoolWorkspace } from './pool-workspace'
import { stagePoolEntry, type ChatDraft } from './project-chat'

export function usePoolEntry(
  ui: RoanUiState,
  projects: RoanProjectState,
  owner: string | undefined,
  drafts: Map<string, ChatDraft>
) {
  const entry = ui.poolEntry
  const active = useActiveWorktreeId()
  const id = entry?.worktreeId === undefined ? active : entry.worktreeId
  const row = useWorktreeById(entry ? id : null, 'local')
  const local = useAppStoreFieldsWhen(
    !!row,
    workspaceOwnerKeys,
    (s) => !!id && workspaceIsProvenLocal(s, id),
    false
  )
  const cwd = local && row?.path
  useLayoutEffect(() => {
    if (!entry || !owner || !projects.loaded || projects.loading || projects.error) {
      return
    }
    let live = true
    async function resolve() {
      let workspace: PoolWorkspace | null = null
      if (id && cwd) {
        const info = await window.api.roan.repoInfo(cwd).catch(() => null)
        if (info?.ok) {
          workspace = { ...info, worktreeId: id, cwd }
        }
      }
      if (
        !live ||
        !entry ||
        !owner ||
        getRoanUiState().poolEntry !== entry ||
        projects !== getRoanProjectState() ||
        getRoanAuthState().status?.reviewOwner !== owner
      ) {
        return
      }
      const project = poolEntryProject(entry, projects, workspace)
      const switched = project !== projects.current
      if (switched) {
        // Not the user's own choice, so the project restored after a restart stays theirs.
        selectRoanProject(project, false)
      }
      roanUi.projectsReady(project)
      if (!entry.startup) {
        roanUi.newConversation()
      }
      stagePoolEntry(drafts, { expectedOwner: owner, project }, entry)
      roanUi.poolReady(workspace, switched ? project : '')
    }
    void resolve()
    return () => {
      live = false
    }
  }, [entry, owner, projects, drafts, id, cwd])
}
