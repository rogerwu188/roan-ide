import { rememberChatSite, setChatAuth } from './chat-site'
import { toast } from 'sonner'
import { ROAN_DEFAULT_SCHEDULER_URL } from '../../../../shared/roan/scheduler-url'
import { serverText } from './server-text'
import { translate } from '@/i18n/i18n'
import { useSyncExternalStore } from 'react'
import { setPoolChatOnly } from '../../../../shared/agent-launch/choices/structured-native-chat-launch-route'
import { poolChatSupport, type PoolChatSupport } from '../../../../shared/roan/pool-selection'
import { canRunRoanNative, canUsePoolExecutor } from '../../../../shared/roan/execution-policy'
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
  pool?: PoolChatSupport
  status: RoanAuthStatus | null
}

let state: RoanAuthState = { loading: true, status: null }
const listeners = new Set<() => void>()
let initialized = false
let refreshGeneration = 0

function set({ status }: { status: RoanAuthStatus | null }): void {
  const previous = state.status
  const changed =
    previous?.baseUrl !== status?.baseUrl ||
    previous?.reviewOwner !== status?.reviewOwner ||
    (previous?.me?.email || previous?.me?.name) !== (status?.me?.email || status?.me?.name)
  if (changed) {
    if (previous?.reviewOwner && previous.reviewOwner !== status?.reviewOwner) {
      for (const message of toast.getToasts()) {
        if (String(message.id).startsWith('roan-task:')) {
          toast.dismiss(message.id)
        }
      }
    }
    roanUi.resetAccount(
      roanAuthIsConnected(status) && (isMainWindow() || isProjectWindow() || isWorkspaceWindow()),
      status?.reviewOwner
    )
  }
  const poolMode = typeof window !== 'undefined' && !!window.api?.roan && !canRunRoanNative(status)
  setPoolChatOnly(poolMode)
  const connected = poolMode && canUsePoolExecutor(status)
  const previousPool = connected && !changed ? state.pool : undefined
  const snapshot = { loading: false, status, pool: previousPool }
  state = snapshot
  setChatAuth(status)
  notify()
  if (connected) {
    // Never apply a late response from a different login or execution source.
    void Promise.resolve()
      .then(() => window.api.roan.getPoolChatSupport())
      .catch(() => previousPool ?? poolChatSupport(0, null))
      .then((pool) => {
        if (state === snapshot) {
          state = { ...snapshot, pool }
          notify()
        }
      })
  }
}

function notify(): void {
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
  setPoolChatOnly(true)
  window.api.roan.onChatSite?.(rememberChatSite)
  window.api.roan.onAuthChanged((status) => {
    // The dialog resolves a pending AI action only on its successful web authorization.
    applyRoanAuthStatus(status)
  })
  if (isMainWindow()) {
    const receiveSite = (): void => {
      void window.api.roan.consumeLoginSite?.().then((site) => {
        if (site) {
          roanUi.openLogin(site)
        }
      })
    }
    window.api.roan.onLoginSuggested?.(receiveSite)
    receiveSite()
  }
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

export function roanSiteLabel(
  site?: { baseUrl: string; siteName?: string } | null,
  t = translate
): string {
  return (
    site?.siteName ||
    (site?.baseUrl === ROAN_DEFAULT_SCHEDULER_URL
      ? t('roan.mainSite', 'ROAN main site')
      : t('roan.otherSite', 'ROAN site'))
  )
}

export type RoanIdentity = { name: string; email: string; role?: string; site: string }

/** `role` is absent when the member is already named after it, e.g. an admin called "Admin". */
export function roanIdentity(status: RoanAuthStatus, t = translate): RoanIdentity {
  const me = status.me
  const role =
    me?.role === 'admin'
      ? t('roan.admin', 'Admin')
      : me?.role === 'owner'
        ? t('roan.projectOwner', 'Project owner')
        : me?.role === 'member'
          ? t('roan.member', 'Member')
          : serverText(me, 'role_label') ||
            me?.role ||
            t('roan.roleUnconfirmed', 'Role unconfirmed')
  const name = me?.name?.trim() || t('roan.signedIn', 'Signed in')
  return {
    name,
    email: me?.email || t('roan.noEmailProvided', 'No email provided'),
    role: name.toLowerCase() === role.trim().toLowerCase() ? undefined : role,
    site: roanSiteLabel(status, t)
  }
}

export function roanIdentityLabel(status: RoanAuthStatus, t = translate): string {
  const { name, email, role, site } = roanIdentity(status, t)
  return [name, email, role, site].filter(Boolean).join(' · ')
}

// Links to the site's IDE page (plugins, feedback and help) follow the account at click time.
export function roanSitePage(): string {
  const origin = getRoanAuthState().status?.baseUrl ?? ROAN_DEFAULT_SCHEDULER_URL
  return new URL('/v1/ide/downloads', origin).href
}

/** The signed-in site's online docs, for Help › Docs. */
export function roanSiteDocs(): string {
  const origin = getRoanAuthState().status?.baseUrl ?? ROAN_DEFAULT_SCHEDULER_URL
  return new URL('/admin#docs', origin).href
}
