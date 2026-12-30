import { buildLinearWorkspaceSource } from '../../../../shared/new-workspace/workspace-source'
import type { LinkedWorkItemSummary } from '@/lib/workspace/creation/new-workspace'
import {
  buildProjectWindowComposerModalData,
  buildWorkspaceWindowComposerModalData
} from '@/lib/workspace/creation/project-window-create-target'
import type { WorkspaceCreationTargetHint } from '@/lib/workspace/creation/project-host-workspace-target'
import { getLinearIssueWorkspaceName } from '../../../../shared/workspace/naming/workspace-name'
import { selectFolderWorkspaces } from '@/store/workspaces/catalog/workspace-record-fields'
import type { AppState } from '../../store/types'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'

type NewWorkspaceShortcutModalData = {
  telemetrySource: 'shortcut'
  initialRepoId?: string
  initialProjectGroupId?: string
  initialWorkspaceTarget?: WorkspaceCreationTargetHint
  lockProject?: boolean
  prefilledName?: string
  linkedWorkItem?: LinkedWorkItemSummary
}

export function buildNewWorkspaceShortcutModalData(
  state: Pick<AppState, 'activeView' | 'taskPageData'> &
    Partial<
      Pick<
        AppState,
        | 'repos'
        | 'projectHostSetups'
        | 'folderWorkspaces'
        | 'activeWorkspaceKey'
        | 'activeWorktreeId'
        | 'activeWorkspaceExecutionHostId'
        | 'activeRepoId'
      >
    >
): NewWorkspaceShortcutModalData {
  const scopedWindowSeed =
    buildProjectWindowComposerModalData(
      {
        repos: state.repos ?? [],
        projectHostSetups: state.projectHostSetups ?? []
      },
      'shortcut'
    ) ??
    buildWorkspaceWindowComposerModalData(
      {
        repos: state.repos ?? [],
        projectHostSetups: state.projectHostSetups ?? [],
        folderWorkspaces: selectFolderWorkspaces(state),
        activeWorkspaceKey: state.activeWorkspaceKey,
        activeWorktreeId: state.activeWorktreeId,
        activeWorkspaceExecutionHostId: state.activeWorkspaceExecutionHostId,
        activeRepoId: state.activeRepoId
      },
      'shortcut'
    )
  const linearIssue =
    state.activeView === 'tasks' ? (state.taskPageData.openLinearIssue ?? null) : null
  if (!linearIssue) {
    return scopedWindowSeed
      ? { ...scopedWindowSeed, telemetrySource: 'shortcut' }
      : { telemetrySource: 'shortcut' }
  }

  return {
    ...(scopedWindowSeed ? scopedWindowSeed : undefined),
    telemetrySource: 'shortcut',
    prefilledName: getLinearIssueWorkspaceName(linearIssue),
    // Preserve the Linear issue when starting a workspace from the keyboard.
    linkedWorkItem: buildLinearWorkspaceSource(linearIssue)
  }
}

export function openNewWorkspaceFromShortcut(
  state: Pick<AppState, 'activeModal' | 'activeView' | 'taskPageData' | 'openModal'> &
    Partial<
      Pick<
        AppState,
        | 'repos'
        | 'projectHostSetups'
        | 'folderWorkspaces'
        | 'activeWorkspaceKey'
        | 'activeWorktreeId'
        | 'activeWorkspaceExecutionHostId'
        | 'activeRepoId'
      >
    >
): void {
  const ui = getRoanUiState()
  if (state.activeModal !== 'none' || ui.newTask.open || ui.loginOpen) {
    return
  }
  roanUi.closePanel()
  state.openModal('new-workspace-composer', buildNewWorkspaceShortcutModalData(state))
}
