import { translate } from '@/i18n/i18n'
import { getRoanUiState, roanUi } from './roan-ui-state'
import { useSyncExternalStore } from 'react'
import { taskRepositoryFields } from '../../../../shared/roan/task-repository'
import type { RoanProjectAdapter, RoanProjectOption } from '../../../../shared/roan/types'

/** 渲染层共享的项目列表与当前项目（新建任务弹框与工作台任务列表共用）。 */

export type RoanProjectState = {
  repositoryError?: string
  dispatchToolsSupported?: boolean
  loaded: boolean
  loading: boolean
  projects: RoanProjectOption[]
  error: string | null
  /** 当前项目键（POST /v1/tasks 的 project 参数），空串表示未选。 */
  current: string
  /** The project the user last chose, kept while viewing all projects. */
  last: string
}

let state: RoanProjectState = {
  loaded: false,
  loading: false,
  projects: [],
  error: null,
  current: '',
  last: ''
}
const listeners = new Set<() => void>()
let requestSeq = 0
let sessionSeq = 0

function set(patch: Partial<RoanProjectState>): void {
  if (patch.current !== undefined && patch.current !== state.current) {
    patch.repositoryError = undefined
    roanUi.selectTask(null)
  }
  state = { ...state, ...patch }
  for (const listener of listeners) {
    listener()
  }
}

export function projectOptionValue(p: RoanProjectOption): string {
  return String(p.project || p.key || p.name || '')
}

export function projectOptionLabel(p: RoanProjectOption): string {
  return String(
    p.display_name ||
      p.name ||
      p.project ||
      p.key ||
      translate('roan.untitledProject', 'Untitled project')
  )
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getRoanProjectState(): RoanProjectState {
  return state
}

export function useRoanProjects(): RoanProjectState {
  return useSyncExternalStore(subscribe, getRoanProjectState, getRoanProjectState)
}

/** 仅首次加载使用上次项目或单项目默认值。刷新时保留「全部项目」，不代替用户切换。 */
export async function refreshRoanProjects(preferred?: string): Promise<void> {
  const seq = ++requestSeq
  set({ loading: true })
  try {
    const [res, settings] = await Promise.all([
      window.api.roan.listProjects(),
      window.api.roan.getSettings().catch(() => null)
    ])
    if (seq !== requestSeq) {
      return
    }
    if (!res.ok || !Array.isArray(res.projects)) {
      set({
        loading: false,
        loaded: true,
        error:
          res.errorMsg ||
          res.errorCode ||
          translate('roan.couldntLoadProjects', 'Couldn’t load projects')
      })
      return
    }
    const projects = res.projects
    const values = projects.map(projectOptionValue)
    const useDefault = !state.loaded && !getRoanUiState().selectedTaskId
    let current = ''
    if (preferred && values.includes(preferred)) {
      current = preferred
    } else if (state.current && values.includes(state.current)) {
      current = state.current
    } else if (useDefault && settings?.lastProject && values.includes(settings.lastProject)) {
      current = settings.lastProject
    } else if (useDefault && projects.length === 1) {
      current = values[0]
    }
    set({
      loading: false,
      loaded: true,
      projects,
      error: null,
      current,
      last: state.last || settings?.lastProject || '',
      dispatchToolsSupported: res.dispatchToolsSupported === true
    })
  } catch (err) {
    if (seq !== requestSeq) {
      return
    }
    set({
      loading: false,
      loaded: true,
      error: err instanceof Error ? err.message : String(err)
    })
  }
}

/** 切换当前项目并记入本地设置（空串只清空当前视图，不覆盖上次项目）。自动匹配时 remember 传 false。 */
export function selectRoanProject(value: string, remember = true): void {
  set({ current: value, ...(value && remember ? { last: value } : {}) })
  if (value && remember) {
    void window.api.roan.updateSettings({ lastProject: value }).catch(() => undefined)
  }
}

/** 服务端在 CLIENT_PROJECT_UNSET 里返回的项目列表：替换下拉并等待用户重新选择。 */
export function applyRoanProjectOptions(projects: RoanProjectOption[]): void {
  requestSeq += 1
  set({ loading: false, loaded: true, projects, error: null, current: '' })
}

/** 与调度中心 clean_project_name 一致：项目名最多 32 个字（按码点计）。 */
export const ROAN_PROJECT_NAME_MAX = 32

export function roanProjectNameLength(name: string): number {
  return Array.from(name.trim()).length
}

export type RoanCreateProjectResult = {
  ok: boolean
  errorMsg?: string
  project?: RoanProjectOption
  /** 项目已建成、但关联仓库失败时的一行提示；不影响派单。 */
  repoError?: string
}

/** Returns why the repository could not be linked, or undefined when it was. */
async function addRepository(project: string, repo: string): Promise<string | undefined> {
  // An address with an account or token in it is neither sent nor shown.
  if (!taskRepositoryFields({ prompt: '', repo })) {
    return translate(
      'roan.repositoryAddressInvalid',
      'This repository address can’t be used. Enter owner/name or a clone address without an account, password or token.'
    )
  }
  try {
    const linked = await window.api.roan.addProjectRepo(project, repo)
    return linked.ok
      ? undefined
      : linked.errorMsg ||
          linked.errorCode ||
          translate('roan.couldntLinkRepository', 'Couldn’t link repository')
  } catch (err) {
    return err instanceof Error ? err.message : String(err)
  }
}

function createdWithoutRepository(repo: string, reason: string): string {
  return taskRepositoryFields({ prompt: '', repo })
    ? translate(
        'roan.projectCreatedCouldntLink',
        'Project created. Couldn’t link {{value0}} ({{value1}}).',
        { value0: repo, value1: reason }
      )
    : translate(
        'roan.projectCreatedWithoutRepository',
        'Project created without a code repository. {{reason}}',
        { reason }
      )
}

/** Links a repository to an existing project. Returns the reason when it fails. */
export async function linkRoanRepository(
  project: string,
  rawRepo: string
): Promise<string | undefined> {
  const repo = rawRepo.trim()
  const session = sessionSeq
  const error = await addRepository(project, repo)
  if (error || session !== sessionSeq) {
    return error
  }
  // Show the link right away, even if the refresh below fails.
  set({
    projects: state.projects.map((option) =>
      projectOptionValue(option) === project && !option.repos?.includes(repo)
        ? { ...option, repos: [...(option.repos ?? []), repo] }
        : option
    )
  })
  await refreshRoanProjects()
  return undefined
}

/** Creates a project, then links the optional repository. A failed link keeps the project. */
export async function createRoanProjectWithRepository(
  name: string,
  rawRepo: string
): Promise<RoanCreateProjectResult> {
  const result = await createRoanProject(name)
  const repo = rawRepo.trim()
  if (!repo || !result.ok || !result.project) {
    return result
  }
  const project = projectOptionValue(result.project)
  const session = sessionSeq
  const reason = await linkRoanRepository(project, repo)
  if (!reason) {
    return result
  }
  const repoError = createdWithoutRepository(repo, reason)
  if (session === sessionSeq && state.current === project) {
    set({ repositoryError: repoError })
  }
  return { ...result, repoError }
}

/**
 * 新建项目并选中。传入 options（新建任务对话框）时按网页首次引导的字段建项目，
 * 有仓库则再 POST /v1/projects/{name}/repos 关联，最后刷新列表并保持选中新项目。
 */
export async function createRoanProject(
  rawName: string,
  options?: { defaultAdapter?: RoanProjectAdapter; repo?: string }
): Promise<RoanCreateProjectResult> {
  const name = rawName.trim()
  if (!name) {
    return { ok: false, errorMsg: translate('roan.enterAProjectName', 'Enter a project name') }
  }
  if (roanProjectNameLength(name) > ROAN_PROJECT_NAME_MAX) {
    return {
      ok: false,
      errorMsg: translate(
        'roan.useUpToCharactersForTheProjectName',
        'Use up to {{value0}} characters for the project name',
        { value0: ROAN_PROJECT_NAME_MAX }
      )
    }
  }
  const session = sessionSeq
  const res = options
    ? await window.api.roan.createProject(name, { defaultAdapter: options.defaultAdapter ?? '' })
    : await window.api.roan.createProject(name)
  if (session !== sessionSeq) {
    return {
      ok: false,
      errorMsg: translate(
        'roan.signInChangedRefreshTheProjectList',
        'Sign-in changed. Refresh the project list.'
      )
    }
  }
  if (!res.ok) {
    return {
      ok: false,
      errorMsg:
        res.errorMsg ||
        res.errorCode ||
        translate('roan.couldntCreateProject', 'Couldn’t create project')
    }
  }
  const created = res.project
  const createdValue = created ? projectOptionValue(created) : ''
  if (!created || !createdValue) {
    return {
      ok: false,
      errorMsg: translate(
        'roan.missingProjectIDRefreshTheProjectList',
        'Missing project ID. Refresh the project list.'
      )
    }
  }
  // 较早发出的列表请求不能覆盖刚创建的项目。
  requestSeq += 1
  const projects = state.projects.filter((p) => projectOptionValue(p) !== createdValue)
  set({ loaded: true, loading: false, projects: [...projects, created], error: null })
  selectRoanProject(createdValue)
  if (!options) {
    // Only the project list reports the caller's role on a newly created project.
    if (state.dispatchToolsSupported && !created.my_role) {
      await refreshRoanProjects()
    }
    return { ok: true, project: created }
  }
  let repoError: string | undefined
  const repo = options.repo?.trim()
  if (repo) {
    const reason = await addRepository(createdValue, repo)
    repoError = reason && createdWithoutRepository(repo, reason)
  }
  if (session === sessionSeq) {
    await refreshRoanProjects(createdValue)
  }
  return { ok: true, project: created, ...(repoError ? { repoError } : {}) }
}

export function clearRepositoryError(): void {
  if (state.repositoryError) {
    set({ repositoryError: undefined })
  }
}

export function resetRoanProjects(): void {
  sessionSeq += 1
  requestSeq += 1
  set({
    loaded: false,
    loading: false,
    projects: [],
    error: null,
    current: '',
    last: '',
    dispatchToolsSupported: false
  })
}
