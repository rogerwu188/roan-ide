import { useSyncExternalStore } from 'react'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { isMainWindow } from '@/lib/workspace/ownership/window-ownership-identity'
import { roanUi } from './roan-ui-state'

/** 渲染层共享的 ROAN 登录态（主进程钥匙串 + 调度中心 /v1/me）。 */

export type RoanAuthState = {
  loading: boolean
  status: RoanAuthStatus | null
}

let state: RoanAuthState = { loading: true, status: null }
const listeners = new Set<() => void>()
let initialized = false
let refreshGeneration = 0

function set({ status }: { status: RoanAuthStatus | null }): void {
  const previous = state.status
  if (
    previous?.baseUrl !== status?.baseUrl ||
    previous?.reviewOwner !== status?.reviewOwner ||
    (previous?.me?.email || previous?.me?.name) !== (status?.me?.email || status?.me?.name)
  ) {
    roanUi.resetAccount(roanAuthIsConnected(status) && isMainWindow(), status?.reviewOwner)
  }
  state = { loading: false, status }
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
  refreshGeneration++
  set({ status })
}

export async function refreshRoanAuth(): Promise<RoanAuthStatus | null> {
  if (typeof window === 'undefined' || !window.api?.roan) {
    set({ status: null })
    return null
  }
  const generation = ++refreshGeneration
  try {
    const status = await window.api.roan.getAuthStatus()
    if (generation !== refreshGeneration) {
      return state.status
    }
    set({ status })
    return status
  } catch {
    if (generation !== refreshGeneration) {
      return state.status
    }
    set({ status: null })
    return null
  }
}

export function initRoanAuth(): void {
  if (initialized) {
    return
  }
  initialized = true
  if (typeof window === 'undefined' || !window.api?.roan) {
    set({ status: null })
    return
  }
  window.api.roan.onAuthChanged(applyRoanAuthStatus)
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

export function roanIdentityLabel(status: RoanAuthStatus): string {
  const me = status.me
  const role =
    me?.role === 'admin'
      ? '管理员'
      : me?.role === 'owner'
        ? '项目负责人'
        : me?.role_label || (me?.role === 'member' ? '成员' : me?.role || '角色待确认')
  return [me?.name || '已登录', me?.email || '邮箱未提供', role, roanAuthHost(status.baseUrl)].join(
    ' · '
  )
}
