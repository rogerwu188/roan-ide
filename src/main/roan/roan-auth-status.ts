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
  const baseUrl = roanBaseUrl()
  return verifyRoanIdentity(baseUrl, await loadRoanKey(baseUrl))
}

export async function verifyRoanIdentity(
  baseUrl: string,
  { key, source, email, role }: Awaited<ReturnType<typeof loadRoanKey>>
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
      errorCode: res.errorCode,
      errorMsg: res.errorMsg
    }
  }
  const identity = typeof res.data?.name === 'string' && res.data.name.trim() ? res.data : null
  // 旧服务端把 agent 的权限范围映射为 member，省略了成员本人的邮箱。
  const limited = identity?.via === 'client' && !identity.email && identity.role === 'member'
  const me = identity
    ? {
        name: identity.name,
        email: identity.email || email,
        role: limited ? role : identity.role || role,
        role_label: limited ? undefined : identity.role_label,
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
