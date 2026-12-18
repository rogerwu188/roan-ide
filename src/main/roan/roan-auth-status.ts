import { BrowserWindow } from 'electron'
import type { RoanAuthStatus, RoanWebAuthResult } from '../../shared/roan/types'
import { getMe, roanBaseUrl } from './roan-client'
import { keyPrefix, loadRoanKey } from './roan-keychain'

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

/** 只暴露前缀与身份，完整密钥永不离开主进程/钥匙串。 */
export async function getRoanAuthStatus(): Promise<RoanAuthStatus> {
  const baseUrl = roanBaseUrl()
  const { key, source } = await loadRoanKey()
  if (!key) {
    return { configured: false, source: 'none', keyPrefix: null, baseUrl, me: null }
  }
  const res = await getMe()
  if (!res.ok) {
    return {
      configured: true,
      source,
      keyPrefix: keyPrefix(key),
      baseUrl,
      me: null,
      errorCode: res.errorCode,
      errorMsg: res.errorMsg
    }
  }
  return { configured: true, source, keyPrefix: keyPrefix(key), baseUrl, me: res.data ?? null }
}
