import { useSyncExternalStore } from 'react'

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
  panelOpen: boolean
  tab: RoanTab
  loginOpen: boolean
  newTask: { open: boolean; seed: RoanNewTaskSeed | null }
  selectedTaskId: string | null
  diff: RoanDiffTarget | null
}

let state: RoanUiState = {
  panelOpen: false,
  tab: 'tasks',
  loginOpen: false,
  newTask: { open: false, seed: null },
  selectedTaskId: null,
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
let awaitingProjects = false

function readView(): RoanTab | 'editor' | null {
  try {
    const view = viewKey && window.localStorage.getItem(viewKey)
    return view === 'tasks' || view === 'workers' || view === 'settings' || view === 'editor'
      ? view
      : null
  } catch {
    return null
  }
}

function rememberView(view: RoanTab | 'editor'): void {
  awaitingProjects = false
  if (viewKey) {
    try {
      window.localStorage.setItem(viewKey, view)
    } catch {
      // 存储不可用时仍可在当前窗口切换。
    }
  }
}

export const roanUi = {
  resetAccount(mainWindow = false, owner?: string): void {
    viewKey = mainWindow && owner ? `roan.shell.view.v1.${owner}` : null
    const view = readView()
    awaitingProjects = mainWindow && !view
    set({
      panelOpen: !!view && view !== 'editor',
      tab: view && view !== 'editor' ? view : 'tasks',
      newTask: { open: false, seed: null },
      selectedTaskId: null,
      diff: null
    })
  },
  projectsReady(current: string): void {
    if (!awaitingProjects) {
      return
    }
    awaitingProjects = false
    if (!current && !state.newTask.open) {
      set({ panelOpen: true, tab: 'tasks' })
    }
  },
  openPanel(tab: RoanTab = 'tasks'): void {
    rememberView(tab)
    set({ panelOpen: true, tab, diff: null })
  },
  closePanel(): void {
    rememberView('editor')
    set({ panelOpen: false, diff: null })
  },
  setTab(tab: RoanTab): void {
    rememberView(tab)
    set({ tab, diff: null })
  },
  openLogin(): void {
    set({ loginOpen: true })
  },
  closeLogin(): void {
    set({ loginOpen: false })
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
    set({ selectedTaskId: taskId, diff: null })
  },
  openDiff(target: RoanDiffTarget): void {
    set({ diff: target })
  },
  closeDiff(): void {
    set({ diff: null })
  }
}
