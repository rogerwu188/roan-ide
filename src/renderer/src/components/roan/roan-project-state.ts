import { roanUi } from './roan-ui-state'
import { useSyncExternalStore } from 'react'
import type { RoanProjectAdapter, RoanProjectOption } from '../../../../shared/roan/types'

/** 渲染层共享的项目列表与当前项目（新建任务弹框与工作台任务列表共用）。 */

export type RoanProjectState = {
  loaded: boolean
  loading: boolean
  projects: RoanProjectOption[]
  error: string | null
  /** 当前项目键（POST /v1/tasks 的 project 参数），空串表示未选。 */
  current: string
}

let state: RoanProjectState = {
  loaded: false,
  loading: false,
  projects: [],
  error: null,
  current: ''
}
const listeners = new Set<() => void>()
let requestSeq = 0
let sessionSeq = 0

function set(patch: Partial<RoanProjectState>): void {
  if (patch.current !== undefined && patch.current !== state.current) {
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
  return String(p.display_name || p.name || p.project || p.key || '未命名项目')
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

/** 拉取 GET /v1/projects；未指定 preferred 时优先保留当前项目，其次本地设置里的上次项目，单项目自动选中。 */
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
    if (!res.ok) {
      set({
        loading: false,
        loaded: true,
        error: res.errorMsg || res.errorCode || '读取项目列表失败'
      })
      return
    }
    const projects = res.projects ?? []
    const values = projects.map(projectOptionValue)
    let current = ''
    if (preferred && values.includes(preferred)) {
      current = preferred
    } else if (state.current && values.includes(state.current)) {
      current = state.current
    } else if (settings?.lastProject && values.includes(settings.lastProject)) {
      current = settings.lastProject
    } else if (projects.length === 1) {
      current = values[0]
    }
    set({ loading: false, loaded: true, projects, error: null, current })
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

/** 切换当前项目并记入本地设置（空串只清空当前视图，不覆盖上次项目）。 */
export function selectRoanProject(value: string): void {
  set({ current: value })
  if (value) {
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
    return { ok: false, errorMsg: '请填写项目名' }
  }
  if (roanProjectNameLength(name) > ROAN_PROJECT_NAME_MAX) {
    return { ok: false, errorMsg: `项目名最多 ${ROAN_PROJECT_NAME_MAX} 个字` }
  }
  const session = sessionSeq
  const res = options
    ? await window.api.roan.createProject(name, { defaultAdapter: options.defaultAdapter ?? '' })
    : await window.api.roan.createProject(name)
  if (session !== sessionSeq) {
    return { ok: false, errorMsg: '登录状态已变更，请刷新项目列表' }
  }
  if (!res.ok) {
    return { ok: false, errorMsg: res.errorMsg || res.errorCode || '新建项目失败' }
  }
  const created = res.project
  const createdValue = created ? projectOptionValue(created) : ''
  if (!created || !createdValue) {
    return { ok: false, errorMsg: '未收到新项目编号，请刷新项目列表' }
  }
  // 较早发出的列表请求不能覆盖刚创建的项目。
  requestSeq += 1
  const projects = state.projects.filter((p) => projectOptionValue(p) !== createdValue)
  set({ loaded: true, loading: false, projects: [...projects, created], error: null })
  selectRoanProject(createdValue)
  if (!options) {
    return { ok: true, project: created }
  }
  let repoError: string | undefined
  const repo = options.repo?.trim()
  if (repo) {
    try {
      const linked = await window.api.roan.addProjectRepo(createdValue, repo)
      if (!linked.ok) {
        repoError = linked.errorMsg || linked.errorCode || '关联仓库失败'
      }
    } catch (err) {
      repoError = err instanceof Error ? err.message : String(err)
    }
    if (repoError) {
      repoError = `项目已创建，但关联仓库 ${repo} 失败：${repoError}`
    }
  }
  if (session === sessionSeq) {
    await refreshRoanProjects(createdValue)
  }
  return { ok: true, project: created, ...(repoError ? { repoError } : {}) }
}

export function resetRoanProjects(): void {
  sessionSeq += 1
  requestSeq += 1
  set({ loaded: false, loading: false, projects: [], error: null, current: '' })
}
