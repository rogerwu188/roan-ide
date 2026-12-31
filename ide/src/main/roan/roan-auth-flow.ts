import { translateMain } from '../i18n/main-translate'
import { shell } from 'electron'
import type { RoanActionResult, RoanWebAuthStartResult } from '../../shared/roan/types'
import { roanBaseUrl } from './roan-client'
import { normalizeRoanBaseUrl } from './roan-settings'
import { broadcastWebAuthStarted } from './roan-auth-status'
import { closeLoopback, createSession, persistPending, startLoopback } from './roan-auth-session'
import { flow, clearPending, scheduleExpiry } from './roan-auth-pending'
import { processCallback } from './roan-auth-complete'
export { failWebAuth, consumeRoanWebAuthResult } from './roan-auth-pending'
export { processCallback, switchRoanAccount } from './roan-auth-complete'

/** example-change 网页授权：内存中的一次性 state（5 分钟）+ 127.0.0.1 回环监听（2 分钟）+ roan://auth 回调。 */

const APP_REDIRECT = 'roan://auth'

async function openAuthUrl(url: string): Promise<{ ok: true } | { ok: false; errorMsg: string }> {
  try {
    await shell.openExternal(url)
    return { ok: true }
  } catch {
    return {
      ok: false,
      errorMsg: translateMain('roan.cantOpenTheDefaultBrowser', 'Can’t open the default browser')
    }
  }
}

function buildConnectUrl(baseUrl: string, state: string, redirect: string, email?: string): string {
  const url = new URL('/admin/connect/ide', baseUrl)
  url.searchParams.set('state', state)
  url.searchParams.set('redirect', redirect)
  if (email) {
    url.searchParams.set('email', email)
  }
  return url.href
}

export async function startRoanWebAuth(
  rawBaseUrl?: string,
  options?: { loopback?: boolean; email?: string }
): Promise<RoanWebAuthStartResult> {
  let baseUrl: string
  if (typeof rawBaseUrl === 'string' && rawBaseUrl.trim()) {
    const normalized = normalizeRoanBaseUrl(rawBaseUrl)
    if (!normalized.ok) {
      return { ok: false, errorCode: 'INVALID_BASE_URL', errorMsg: normalized.errorMsg }
    }
    baseUrl = normalized.url
  } else {
    const normalized = normalizeRoanBaseUrl(roanBaseUrl())
    if (!normalized.ok) {
      return { ok: false, errorCode: 'INVALID_BASE_URL', errorMsg: normalized.errorMsg }
    }
    baseUrl = normalized.url
  }
  if (!baseUrl.startsWith('https://')) {
    return {
      ok: false,
      errorCode: 'INVALID_BASE_URL',
      errorMsg: translateMain('roan.siteHttps', 'Enter a valid HTTPS site address.')
    }
  }
  if (process.env.ROAN_SCHEDULER_URL && roanBaseUrl() !== baseUrl) {
    return {
      ok: false,
      errorCode: 'SERVER_OVERRIDE',
      errorMsg: translateMain(
        'roan.anEnvironmentVariableSetsTheROANOSURL',
        'An environment variable sets the ROAN OS URL'
      )
    }
  }
  if (flow.pending?.completing) {
    return {
      ok: false,
      errorMsg: translateMain(
        'roan.finishingAuthorizationPleaseWait',
        'Finishing authorization. Please wait.'
      )
    }
  }
  const email = typeof options?.email === 'string' ? options.email.trim() : ''
  const wantLoopback = options?.loopback === true
  const reuse =
    wantLoopback &&
    flow.pending !== null &&
    flow.pending.expiresAt > Date.now() &&
    !flow.pending.completing &&
    flow.pending.baseUrl === baseUrl &&
    flow.pending.email === email &&
    !flow.pending.loopbackClosed &&
    Boolean(flow.pending.server)
  let session = flow.pending
  if (!reuse) {
    clearPending()
    session = createSession(baseUrl)
    session.email = email
    flow.pending = session
    persistPending(session)
    if (wantLoopback) {
      await startLoopback(session, processCallback)
    }
    if (flow.pending !== session) {
      closeLoopback(session)
      return { ok: false, errorCode: 'AUTH_CANCELLED' }
    }
    scheduleExpiry(session)
  }
  if (!session) {
    return {
      ok: false,
      errorCode: 'WEB_AUTH_FAILED',
      errorMsg: translateMain(
        'roan.cantStartBrowserAuthorization',
        'Can’t start browser authorization'
      )
    }
  }
  if (wantLoopback && !session.loopbackUrl) {
    return {
      ok: false,
      errorCode: 'LOOPBACK_FAILED',
      errorMsg: translateMain(
        'roan.cantStartTheLocalLoopbackListener',
        'Can’t start the local loopback listener'
      )
    }
  }
  const redirect = wantLoopback ? session.loopbackUrl : APP_REDIRECT
  const url = buildConnectUrl(baseUrl, session.state, redirect, email)
  const opened = await openAuthUrl(url)
  if (flow.pending !== session) {
    return { ok: false, errorCode: 'AUTH_CANCELLED' }
  }
  if (!opened.ok) {
    clearPending()
    return { ok: false, errorCode: 'OPEN_BROWSER_FAILED', errorMsg: opened.errorMsg }
  }
  const expiresIn = Math.max(0, Math.floor((session.expiresAt - Date.now()) / 1000))
  const mode = wantLoopback ? 'loopback' : 'app'
  broadcastWebAuthStarted({ baseUrl, mode, url, expiresIn })
  return {
    ok: true,
    url,
    loopbackUrl: session.loopbackUrl || undefined,
    mode,
    expiresIn
  }
}

export async function cancelRoanWebAuth(): Promise<RoanActionResult> {
  // 系统钥匙串开始写入后不可中断，退出登录也要等写入结束。
  if (flow.credentialWrite) {
    await flow.credentialWrite.catch(() => undefined)
    return {
      ok: false,
      errorCode: 'AUTH_FINALIZING',
      errorMsg: translateMain(
        'roan.cantCancelWhileSavingCredentials',
        'Can’t cancel while saving credentials'
      )
    }
  }
  clearPending()
  return { ok: true }
}
