import { useSyncExternalStore } from 'react'
import type { RoanAuthStatus } from '../../../../shared/roan/types'

/** 渲染层共享的 ROAN 登录态（主进程钥匙串 + 调度中心 /v1/me）。 */

export interface RoanAuthState {
  loading: boolean
  status: RoanAuthStatus | null
}

let state: RoanAuthState = { loading: true, status: null }
const listeners = new Set<() => void>()
let initialized = false

function set(patch: Partial<RoanAuthState>): void {
  state = { ...state, ...patch }
  for (const listener of listeners) {
    listener()
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getRoanAuthState(): RoanAuthState {
  return state
}

export function useRoanAuth(): RoanAuthState {
  return useSyncExternalStore(subscribe, getRoanAuthState, getRoanAuthState)
}

export function applyRoanAuthStatus(status: RoanAuthStatus | null): void {
  set({ loading: false, status })
}

export async function refreshRoanAuth(): Promise<RoanAuthStatus | null> {
  if (typeof window === 'undefined' || !window.api?.roan) {
    set({ loading: false, status: null })
    return null
  }
  try {
    const status = await window.api.roan.getAuthStatus()
    set({ loading: false, status })
    return status
  } catch {
    set({ loading: false, status: null })
    return null
  }
}

export function initRoanAuth(): void {
  if (initialized) {
    return
  }
  initialized = true
  if (typeof window === 'undefined' || !window.api?.roan) {
    set({ loading: false, status: null })
    return
  }
  window.api.roan.onAuthChanged((status) => {
    set({ loading: false, status })
  })
  void refreshRoanAuth()
}

export function roanAuthIsConnected(status: RoanAuthStatus | null): boolean {
  return Boolean(status?.configured && status.me)
}

export function roanAuthHost(baseUrl: string | null | undefined): string {
  if (!baseUrl) {
    return 'agents.roan.life'
  }
  try {
    return new URL(baseUrl).host
  } catch {
    return baseUrl.replace(/^https?:\/\//, '').replace(/\/+$/, '')
  }
}
