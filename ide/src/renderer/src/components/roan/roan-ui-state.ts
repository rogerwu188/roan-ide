import { useSyncExternalStore } from 'react'
import type { PoolEntry, PoolWorkspace } from './pool-workspace'

/** ROAN 工作台浮层状态（任务 / 算力池 / 设置 + 登录 / 新建任务 / diff 弹窗）。 */

export type RoanTab = 'tasks' | 'workers' | 'settings'

export type RoanNewTaskSeed = {
  project?: string
  prompt?: string
  title?: string
  continueFrom?: string
}

export type RoanDiffTarget = {
  repo?: string
  project?: string
  taskId: string
  ref: string
  label?: string
}

export type RoanUiState = {
  poolEntry: PoolEntry | null
  workspace: PoolWorkspace | null
  /** The project a workspace entry just switched to, shown until the user picks or sends something. */
  switchedProject: string
  conversation: number
  panelOpen: boolean
  tab: RoanTab
  loginSite?: string
  loginOpen: boolean
  newTask: { open: boolean; seed: RoanNewTaskSeed | null }
  selectedTaskId: string | null
  mineOnly: boolean
  diff: RoanDiffTarget | null
}

let state: RoanUiState = {
  poolEntry: null,
  workspace: null,
  switchedProject: '',
  conversation: 0,
  panelOpen: false,
  tab: 'tasks',
  loginOpen: false,
  newTask: { open: false, seed: null },
  selectedTaskId: null,
  mineOnly: true,
  diff: null
}

const listeners = new Set<() => void>()

function set(patch: Partial<RoanUiState>): void {
  state = { ...state, ...patch }
  for (const listener of listeners) {
    listener()
  }
}

export function subscribeRoanUi(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getRoanUiState(): RoanUiState {
  return state
}

export function useRoanUi(): RoanUiState {
  return useSyncExternalStore(subscribeRoanUi, getRoanUiState, getRoanUiState)
}

let viewKey: string | null = null
let taskScopeKey: string | null = null
let selectedTaskKey: string | null = null
let restoreTask = false
let finishLogin: ((accepted: boolean) => void) | undefined

function readPreference(key: string | null): string | null {
  try {
    return key && window.localStorage.getItem(key)
  } catch {
    return null
  }
}

function rememberPreference(key: string | null, value: string): void {
  if (key) {
    try {
      window.localStorage.setItem(key, value)
    } catch {
      // 存储不可用时仍可在当前窗口切换。
    }
  }
}

export const roanUi = {
  resetAccount(mainWindow = false, owner?: string): void {
    viewKey = mainWindow && owner ? `roan.shell.view.v1.${owner}` : null
    selectedTaskKey = null
    taskScopeKey = owner ? `roan.tasks.scope.v1.${owner}` : null
    restoreTask = mainWindow && !finishLogin
    set({
      panelOpen: false,
      tab: 'tasks',
      poolEntry: null,
      workspace: null,
      switchedProject: '',
      conversation: state.conversation + 1,
      newTask: { open: false, seed: null },
      selectedTaskId: null,
      mineOnly: readPreference(taskScopeKey) !== 'all',
      diff: null
    })
  },
  projectsReady(current: string): void {
    if (viewKey) {
      const firstLoad = !selectedTaskKey
      selectedTaskKey = JSON.stringify([viewKey, 'task', current])
      if (state.selectedTaskId) {
        rememberPreference(selectedTaskKey, state.selectedTaskId)
      } else if (
        firstLoad &&
        restoreTask &&
        current &&
        state.tab === 'tasks' &&
        !state.newTask.open
      ) {
        // Restore only the ID. Task detail and event access are checked again on the server.
        const id = readPreference(selectedTaskKey)
        if (id && /^[\w-]+$/.test(id)) {
          set({ selectedTaskId: id })
        }
      }
    }
    restoreTask = false
  },
  openPool(entry?: PoolEntry): void {
    restoreTask = false
    set({
      panelOpen: true,
      tab: 'tasks',
      selectedTaskId: null,
      diff: null,
      poolEntry: entry ?? {},
      conversation: state.conversation + 1
    })
  },
  poolReady(workspace: PoolWorkspace | null, switchedProject = ''): void {
    set({ workspace, poolEntry: null, switchedProject })
  },
  newConversation(): void {
    restoreTask = false
    rememberPreference(selectedTaskKey, '')
    set({
      selectedTaskId: null,
      switchedProject: '',
      conversation: state.conversation + 1,
      diff: null
    })
  },
  openPanel(tab: RoanTab = 'tasks'): void {
    set({ panelOpen: true, tab, diff: null })
  },
  closePanel(): void {
    if (!state.panelOpen && !state.diff) {
      return
    }
    set({ panelOpen: false, diff: null })
  },
  setTab(tab: RoanTab): void {
    set({ tab, diff: null })
  },
  openLogin(loginSite?: string): void {
    set({ loginOpen: true, loginSite })
  },
  requestLogin(): Promise<boolean> {
    if (finishLogin) {
      return Promise.resolve(false)
    }
    return new Promise((resolve) => {
      finishLogin = resolve
      set({ loginOpen: true })
    })
  },
  closeLogin(accepted = false): void {
    const finish = finishLogin
    finishLogin = undefined
    set({ loginOpen: false, loginSite: undefined })
    finish?.(accepted)
  },
  openNewTask(seed: RoanNewTaskSeed = {}): void {
    if (state.newTask.open) {
      return
    }
    set({ newTask: { open: true, seed } })
  },
  closeNewTask(): void {
    set({ newTask: { open: false, seed: null } })
  },
  selectTask(taskId: string | null): void {
    rememberPreference(selectedTaskKey, taskId ?? '')
    set({ selectedTaskId: taskId, switchedProject: '', diff: null })
  },
  setMineOnly(mineOnly: boolean): void {
    rememberPreference(taskScopeKey, mineOnly ? 'mine' : 'all')
    set({ mineOnly })
  },
  openDiff(target: RoanDiffTarget): void {
    set({ diff: target })
  },
  closeDiff(): void {
    set({ diff: null })
  }
}
