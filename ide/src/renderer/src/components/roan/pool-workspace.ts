import { repositoryId, taskRepositoryFields } from '../../../../shared/roan/task-repository'
import type { RoanProjectOption, RoanRepoInfo } from '../../../../shared/roan/types'
import { projectOptionValue } from './roan-project-state'

export type PoolHistoryMessage = { role: 'user' | 'assistant'; text: string }

export type PoolEntry = {
  startup?: boolean
  worktreeId?: string | null
  prompt?: string
  history?: readonly PoolHistoryMessage[]
  files?: File[]
}

export type PoolWorkspace = RoanRepoInfo & { worktreeId: string; cwd: string }

export function linkedRepositories(project?: RoanProjectOption): string[] {
  return Array.isArray(project?.repos)
    ? project.repos.filter(
        (repo) =>
          typeof repo === 'string' && !!repo.trim() && !!taskRepositoryFields({ prompt: '', repo })
      )
    : []
}

export function matchPoolProject(projects: RoanProjectOption[], workspace: RoanRepoInfo) {
  const id = repositoryId(workspace.remoteUrl || workspace.repo || '')
  if (!id) {
    return undefined
  }
  const matches = projects.filter((project) =>
    linkedRepositories(project).some((repo) => repositoryId(repo) === id)
  )
  return matches.length === 1 ? matches[0] : undefined
}

/** The branch the project's administrator chose for coding tasks. It applies to the project's own repositories. */
export function projectBaseRef(project: RoanProjectOption | undefined, repo: string): string {
  const id = repositoryId(repo)
  const own = [...linkedRepositories(project), project?.default_repo].some(
    (value) => typeof value === 'string' && !!id && repositoryId(value) === id
  )
  const ref = own && project?.default_base_ref
  return typeof ref === 'string' ? ref.trim() : ''
}

/** The workspace's own repository, when its address can be linked to a project. */
export function workspaceRepository(workspace?: RoanRepoInfo | null): string {
  const remote = (workspace?.remoteUrl || workspace?.repo || '').trim()
  return repositoryId(remote) && taskRepositoryFields({ repo: remote, prompt: '' }) ? remote : ''
}

/** A clone address without its host, for example "owner/name". */
export function repositoryName(repo: string): string {
  return repo
    .trim()
    .replace(/^[a-z]+:\/\/[^/]+\/|^[\w.-]+@[^:/]+:/i, '')
    .replace(/\/+$/, '')
    .replace(/\.git$/i, '')
}

/** Only the project's linked repositories are offered. `local` is the one open in the workspace. */
export function poolRepository(project?: RoanProjectOption, workspace?: RoanRepoInfo | null) {
  const repos = linkedRepositories(project)
  const id = repositoryId(workspaceRepository(workspace))
  const local = (id && repos.find((repo) => repositoryId(repo) === id)) || ''
  const repo = local || (repos.length === 1 ? repos[0] : '')
  const baseRef =
    projectBaseRef(project, repo) ||
    (local ? workspace?.branch : project?.base_ref || project?.default_branch)
  return { repos, repo, baseRef: typeof baseRef === 'string' ? baseRef : '', local }
}

export type PickedRepository = { project: string; repo: string; baseRef: string }

/** A repository picked for another project, or no longer linked, falls back to the defaults. */
export function currentRepository(
  defaults: ReturnType<typeof poolRepository>,
  project: string,
  picked: PickedRepository | null
): { repo: string; baseRef: string } {
  return picked?.project === project && defaults.repos.includes(picked.repo) ? picked : defaults
}

export function repositoryBaseRef(
  project: RoanProjectOption | undefined,
  workspace: RoanRepoInfo | null | undefined,
  repo: string
): string {
  const defaults = poolRepository(project, workspace)
  return repo === defaults.repo ? defaults.baseRef : projectBaseRef(project, repo)
}

/**
 * The project a pool entry opens, or an empty string to let the user choose.
 * Only an entry that names a workspace may leave the current project.
 */
export function poolEntryProject(
  entry: PoolEntry,
  state: { projects: RoanProjectOption[]; current: string; last: string },
  workspace: RoanRepoInfo | null
): string {
  const { projects, current } = state
  const id = repositoryId(workspaceRepository(workspace))
  if (current) {
    const own = projects.find((project) => projectOptionValue(project) === current)
    const linked = linkedRepositories(own).some((repo) => repositoryId(repo) === id)
    if (!entry.worktreeId || !workspace || (id && linked)) {
      return current
    }
  }
  const matched = workspace ? matchPoolProject(projects, workspace) : undefined
  const match = matched ? projectOptionValue(matched) : ''
  // An unmatched workspace must not send its conversation to some other project.
  if (match || entry.startup || entry.worktreeId) {
    return match
  }
  return projects.some((project) => projectOptionValue(project) === state.last) ? state.last : ''
}
