import { serverText } from './server-text'
import { translate } from '@/i18n/i18n'
import { useSyncExternalStore } from 'react'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import {
  isMainWindow,
  isProjectWindow,
  isWorkspaceWindow
} from '@/lib/workspace/ownership/window-ownership-identity'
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
    roanUi.resetAccount(
      roanAuthIsConnected(status) && (isMainWindow() || isProjectWindow() || isWorkspaceWindow()),
      status?.reviewOwner
    )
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
  // The status bar may be hidden for the entire lifetime of a window.
  const refresh = async (): Promise<void> => {
    const next = await refreshRoanAuth()
    const retry = !next || (next.configured && !next.me)
    window.setTimeout(() => void refresh(), retry ? 5_000 : 30_000)
  }
  window.addEventListener('online', () => void refreshRoanAuth())
  void refresh()
}

export function roanAuthIsConnected(status: RoanAuthStatus | null): boolean {
  return Boolean(status?.configured && status.me)
}

export function roanAuthHost(baseUrl: string | null | undefined): string {
  if (!baseUrl) {
    return '127.0.0.1:8787'
  }
  try {
    return new URL(baseUrl).host
  } catch {
    return baseUrl.replace(/^https?:\/\//, '').replace(/\/+$/, '')
  }
}

export function roanIdentityLabel(status: RoanAuthStatus, t = translate): string {
  const me = status.me
  const role =
    me?.role === 'admin'
      ? t('roan.admin', 'Admin')
      : me?.role === 'owner'
        ? t('roan.projectOwner', 'Project owner')
        : serverText(me, 'role_label') ||
          (me?.role === 'member'
            ? t('roan.member', 'Member')
            : me?.role || t('roan.roleUnconfirmed', 'Role unconfirmed'))
  return [
    me?.name || t('roan.signedIn', 'Signed in'),
    me?.email || t('roan.noEmailProvided', 'No email provided'),
    role,
    roanAuthHost(status.baseUrl)
  ].join(' · ')
}
