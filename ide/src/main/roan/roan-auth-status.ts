import { translateMain } from '../i18n/main-translate'
import {
  activeExecution,
  executionGeneration,
  executionStatus,
  nativeDisabledMessage
} from './roan-execution-session'
import { BrowserWindow } from 'electron'
import type { RoanAuthStatus, RoanWebAuthResult, RoanWebAuthStarted } from '../../shared/roan/types'
import { getMeWithKey, roanBaseUrl } from './roan-client'
import { reviewOwner } from './roan-review-comments'
import { loadRoanKey } from './roan-keychain'

export function broadcastAuth(status: RoanAuthStatus): void {
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('roan:authChanged', status)
    }
  }
}

export function broadcastWebAuthResult(result: RoanWebAuthResult): void {
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('roan:webAuthResult', result)
    }
  }
}

export function broadcastWebAuthStarted(started: RoanWebAuthStarted): void {
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('roan:webAuthStarted', started)
    }
  }
}

/** 只暴露身份，完整密钥永不离开主进程/钥匙串。 */
export async function getRoanAuthStatus(): Promise<RoanAuthStatus> {
  const generation = executionGeneration()
  const baseUrl = roanBaseUrl()
  let timer: ReturnType<typeof setTimeout> | undefined
  const unavailable: RoanAuthStatus = {
    configured: true,
    source: 'none',
    keyPrefix: null,
    baseUrl,
    me: null,
    errorCode: 'NETWORK_ERROR',
    errorMsg: translateMain(
      'roan.cantVerifyYourROANOSAccountRightNow',
      'Can’t verify your ROAN OS account right now'
    )
  }
  // Bound the complete check, including a stalled OS credential lookup.
  const status = await Promise.race([
    loadRoanKey(baseUrl).then((loaded) => verifyRoanIdentity(baseUrl, loaded)),
    new Promise<RoanAuthStatus>((resolve) => {
      timer = setTimeout(() => resolve(unavailable), 4_000)
    })
  ])
    .catch(() => unavailable)
    .finally(() => clearTimeout(timer))
  if (generation !== executionGeneration() || baseUrl !== roanBaseUrl()) {
    throw new Error(nativeDisabledMessage())
  }
  const previous = activeExecution()
  const effective = executionStatus(status)
  if (previous !== activeExecution()) {
    broadcastAuth(effective)
  }
  return effective
}

export async function verifyRoanIdentity(
  baseUrl: string,
  { key, source, email }: Awaited<ReturnType<typeof loadRoanKey>>
): Promise<RoanAuthStatus> {
  if (!key) {
    return { configured: false, source: 'none', keyPrefix: null, baseUrl, me: null }
  }
  const res = await getMeWithKey(key, baseUrl)
  if (!res.ok) {
    return {
      configured: true,
      source,
      keyPrefix: null,
      baseUrl,
      me: null,
      errorCode: res.status >= 500 ? 'SERVICE_UNAVAILABLE' : res.errorCode,
      errorMsg: res.errorMsg
    }
  }
  const identity = typeof res.data?.name === 'string' && res.data.name.trim() ? res.data : null
  const me = identity
    ? {
        name: identity.name,
        email: identity.email || email,
        role: identity.role,
        role_label: identity.role_label,
        ...(typeof identity.role_label_en === 'string'
          ? { role_label_en: identity.role_label_en }
          : {}),
        via: identity.via
      }
    : null
  return {
    configured: true,
    source,
    keyPrefix: null,
    baseUrl,
    me,
    reviewOwner: me ? reviewOwner(baseUrl, me.email) : undefined
  }
}
