import { useAppStore } from '@/store/index'
import type { AppState } from '@/store/types'
import { getIndexedReposById } from '@/store/repos/repository-catalog-index'
import { searchRuntimeRepoBaseRefs } from '@/runtime/source-control/references/runtime-repo-client'
import { branchRefLabel } from '../../../../../shared/git/refs/branch-ref-label'
import {
  getRepoExecutionHostId,
  type ExecutionHostId
} from '../../../../../shared/execution-host/execution-host'
import type { Repo } from '../../../../../shared/repository/repo-types'
import {
  pendingCreationChatAgent,
  type WorktreeCreationRequest
} from '@/lib/workspace/creation/pending-worktree-creation'
import {
  getRepoWorkspaceCreationTargetHint,
  type WorkspaceCreationTargetHint
} from '@/lib/workspace/creation/project-host-workspace-target'
import { canPinProjectHostSetup } from '@/lib/workspace/creation/project-host-workspace-target-legacy'
import {
  formatWorkspaceCreateError,
  getWorkspaceCreateErrorPanelHelp,
  type WorkspaceCreateErrorDisplay
} from '@/lib/workspace/creation/workspace-create-error-format'
import { showWorktreeCreationError } from '@/lib/workspace/creation/worktree-creation-surface'

const LISTED_BRANCHES = 5
const BRANCH_LOOKUP_TIMEOUT_MS = 3_000

function findRequestedRepo(
  repos: AppState['repos'],
  request: WorktreeCreationRequest
): Repo | null {
  const hostId: ExecutionHostId | undefined =
    request.workspaceRunContext?.hostId ?? request.executionHostId
  return (
    getIndexedReposById(repos, request.repoId).find(
      (repo) => !hostId || getRepoExecutionHostId(repo) === hostId
    ) ?? null
  )
}

/** Some of the project's branches, for the error text; empty when they cannot be read in time. */
async function listSomeBranches(repo: Repo): Promise<string[]> {
  try {
    const refs = await Promise.race([
      searchRuntimeRepoBaseRefs(getRepoExecutionHostId(repo), repo.id, '', LISTED_BRANCHES + 1),
      new Promise<string[]>((resolve) => {
        window.setTimeout(() => resolve([]), BRANCH_LOOKUP_TIMEOUT_MS)
      })
    ])
    const labels = [...new Set(refs.map(branchRefLabel))]
    return labels.length > LISTED_BRANCHES ? [...labels.slice(0, LISTED_BRANCHES), '…'] : labels
  } catch {
    return []
  }
}

/** The composer's error text, naming the project and its branches when no base branch was found. */
export async function describeWorkspaceCreateError(
  error: unknown,
  repo: Repo
): Promise<WorkspaceCreateErrorDisplay> {
  const display = formatWorkspaceCreateError(error, { projectName: repo.displayName })
  return display.kind === 'missing-base'
    ? formatWorkspaceCreateError(error, {
        projectName: repo.displayName,
        branches: await listSomeBranches(repo)
      })
    : display
}

/** Show a failed background creation, then add the project's branches once they are read. */
export function reportWorktreeCreationFailure(
  creationId: string,
  originView: AppState['activeView'],
  error: unknown,
  retryRequest?: WorktreeCreationRequest
): void {
  const state = useAppStore.getState()
  const request = state.pendingWorktreeCreations[creationId]?.request
  const repo = request ? findRequestedRepo(state.repos, request) : null
  const display = formatWorkspaceCreateError(error, { projectName: repo?.displayName })
  showWorktreeCreationError(state, creationId, originView, display, retryRequest)
  if (!repo || display.kind !== 'missing-base') {
    return
  }
  void describeWorkspaceCreateError(error, repo).then((detailed) => {
    const live = useAppStore.getState()
    const entry = live.pendingWorktreeCreations[creationId]
    // The user may have retried or dismissed it meanwhile.
    if (entry?.status === 'error' && entry.errorKind === 'missing-base') {
      live.updatePendingWorktreeCreation(creationId, {
        errorHelp: getWorkspaceCreateErrorPanelHelp(detailed)
      })
    }
  })
}

/** Reopen the composer for a creation that found no base branch, with the matching picker open. */
export function reopenComposerAfterMissingBase(
  creationId: string,
  openPicker: 'branch' | 'project'
): void {
  const state = useAppStore.getState()
  const entry = state.pendingWorktreeCreations[creationId]
  if (!entry) {
    return
  }
  const { request } = entry
  const context = request.workspaceRunContext
  const repo = findRequestedRepo(state.repos, request)
  let target: WorkspaceCreationTargetHint | null = null
  if (
    context &&
    canPinProjectHostSetup(state.projectHostSetups, context.projectHostSetupId, context.hostId)
  ) {
    target = {
      projectId: context.projectId,
      hostId: context.hostId,
      projectHostSetupId: context.projectHostSetupId
    }
  } else if (repo) {
    target = getRepoWorkspaceCreationTargetHint(repo, state.projectHostSetups)
  }
  state.openModal('new-workspace-composer', {
    ...(request.nameWasGenerated ? {} : { prefilledName: request.displayName || request.name }),
    initialRepoId: request.repoId,
    ...(target ? { initialWorkspaceTarget: target } : {}),
    ...(request.ephemeralVmRecipe
      ? { initialEphemeralVmRecipeId: request.ephemeralVmRecipe.recipeId }
      : {}),
    linkedWorkItem: request.linkedWorkItem ?? null,
    taskSourceContext: request.taskSourceContext ?? null,
    initialParentWorktreeId: request.parentWorktreeId,
    initialWorkspaceStatus: request.workspaceStatus,
    telemetrySource: request.telemetrySource,
    recovery: { note: request.note, agent: request.agent },
    openPicker
  })
  // A chat or prompt typed for the failed task stays readable until the user dismisses it.
  if (pendingCreationChatAgent(entry) === null && !request.quickPrompt.trim()) {
    state.removePendingWorktreeCreation(creationId)
  }
}
