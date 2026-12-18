import { useSyncExternalStore } from 'react'

/** ROAN 工作台浮层状态（任务 / 算力池 / 设置 + 登录 / 新建任务 / diff 弹窗）。 */

export type RoanTab = 'tasks' | 'workers' | 'settings'

export interface RoanNewTaskSeed {
  prompt?: string
  title?: string
  continueFrom?: string
}

export interface RoanDiffTarget {
  taskId: string
  ref: string
  label?: string
}

export interface RoanUiState {
  panelOpen: boolean
  tab: RoanTab
  loginOpen: boolean
  newTask: { open: boolean; seed: RoanNewTaskSeed | null }
  selectedTaskId: string | null
  diff: RoanDiffTarget | null
}

let state: RoanUiState = {
  // 登录后的默认主界面就是 ROAN 工作台。
  panelOpen: true,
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

export const roanUi = {
  openPanel(tab: RoanTab = 'tasks'): void {
    set({ panelOpen: true, tab })
  },
  closePanel(): void {
    set({ panelOpen: false, diff: null })
  },
  setTab(tab: RoanTab): void {
    set({ tab, diff: null })
  },
  openLogin(): void {
    set({ loginOpen: true })
  },
  closeLogin(): void {
    set({ loginOpen: false })
  },
  openNewTask(seed: RoanNewTaskSeed = {}): void {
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
