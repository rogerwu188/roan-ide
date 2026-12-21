import { shell } from 'electron'
import type {
  RoanActionResult,
  RoanWebAuthResult,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import { exchangeConnectCode, roanBaseUrl, type RoanResponse } from './roan-client'
import { saveRoanKey } from './roan-keychain'
import { normalizeRoanBaseUrl, writeRoanSettings } from './roan-settings'
import {
  broadcastAuth,
  broadcastWebAuthResult,
  broadcastWebAuthStarted,
  verifyRoanIdentity
} from './roan-auth-status'

import {
  clearPersistedPending,
  closeLoopback,
  createSession,
  persistPending,
  readPersistedPending,
  startLoopback,
  STATE_TTL_MS,
  type CallbackParams,
  type PendingAuth,
  type WebAuthOutcome
} from './roan-auth-session'
/** STD-85 网页授权：内存中的一次性 state（5 分钟）+ 127.0.0.1 回环监听（2 分钟）+ roan://auth 回调。 */

const APP_REDIRECT = 'roan://auth'

let pending: PendingAuth | null = null
let credentialWrite: Promise<void> | null = null
let lastResult: RoanWebAuthResult | null = null
let lastSuccessAt = 0

function clearPending(): void {
  const session = pending
  pending = null
  if (session) {
    if (session.expiryTimer) {
      clearTimeout(session.expiryTimer)
      session.expiryTimer = null
    }
    closeLoopback(session)
  }
  clearPersistedPending()
}

function rememberResult(result: RoanWebAuthResult, broadcast = true): void {
  lastResult = result
  if (broadcast) {
    broadcastWebAuthResult(result)
  }
}

export function failWebAuth(code: string, message: string): WebAuthOutcome {
  rememberResult({ ok: false, errorCode: code, errorMsg: message })
  return { ok: false, title: '授权未完成', message, errorCode: code }
}

export function consumeRoanWebAuthResult(): RoanWebAuthResult | null {
  const result = lastResult
  lastResult = null
  return result
}

function mapExchangeError(res: RoanResponse<unknown>): { errorCode: string; errorMsg: string } {
  const code = res.errorCode ?? ''
  if (code === 'IDE_CODE_EXPIRED') {
    return { errorCode: code, errorMsg: '授权码已过期，请在 IDE 里重新授权' }
  }
  if (code === 'IDE_CODE_USED') {
    return { errorCode: code, errorMsg: '授权码已用过，请在 IDE 里重新授权' }
  }
  if (code === 'IDE_CODE_INVALID') {
    return { errorCode: code, errorMsg: '授权码无效，请重新授权' }
  }
  if (code === 'CONNECTOR_OWNER_REQUIRED') {
    return { errorCode: code, errorMsg: '该账号已不是调度中心成员，无法完成授权' }
  }
  if (code === 'NETWORK_ERROR') {
    return { errorCode: code, errorMsg: '无法连接调度中心，请检查网络或地址' }
  }
  return { errorCode: 'EXCHANGE_FAILED', errorMsg: '授权失败，请重新授权' }
}

function currentSession(): PendingAuth | null {
  if (pending) {
    return pending
  }
  const persisted = readPersistedPending()
  if (!persisted) {
    return null
  }
  return {
    state: persisted.state,
    baseUrl: persisted.baseUrl,
    expiresAt: persisted.expiresAt,
    loopbackUrl: '',
    server: null,
    loopbackClosed: true,
    loopbackTimer: null,
    expiryTimer: null,
    completing: false
  }
}

export async function processCallback(params: CallbackParams): Promise<WebAuthOutcome> {
  const session = currentSession()
  if (!session) {
    if (Date.now() - lastSuccessAt < 60_000) {
      return { ok: true, title: '已登录，可以回到 ROAN IDE', message: '已登录，可以回到 ROAN IDE' }
    }
    return failWebAuth(
      'NO_PENDING_AUTH',
      '没有进行中的网页授权，请回到 ROAN IDE 重新点击「网页授权」'
    )
  }
  if (session.completing) {
    return { ok: true, title: '正在完成授权', message: '正在完成授权，请稍候' }
  }
  if (session.expiresAt <= Date.now()) {
    clearPending()
    return failWebAuth('AUTH_EXPIRED', '授权会话已过期，请回到 ROAN IDE 重新点击「网页授权」')
  }
  if (!params.state || params.state !== session.state) {
    // state 不一致时不消费当前会话（可能是旧标签页的回调），只提示重新授权。
    const message = '授权回调校验失败（state 不匹配），请回到 ROAN IDE 重新点击「网页授权」'
    rememberResult({ ok: false, errorCode: 'STATE_MISMATCH', errorMsg: message })
    return { ok: false, title: '授权校验失败', message, errorCode: 'STATE_MISMATCH' }
  }
  if (params.error) {
    clearPending()
    if (params.error === 'access_denied') {
      return failWebAuth('ACCESS_DENIED', '已取消网页授权')
    }
    return failWebAuth('WEB_AUTH_ERROR', '网页授权失败，请重试')
  }
  const code = params.code.trim()
  if (!code.startsWith('eci_')) {
    clearPending()
    return failWebAuth('IDE_CODE_INVALID', '授权码无效，请回到 ROAN IDE 重新点击「网页授权」')
  }
  pending = session
  session.completing = true
  const baseUrl = session.baseUrl
  const res = await exchangeConnectCode(code, baseUrl)
  if (pending !== session) {
    return { ok: false, title: '授权已取消', message: '请重新授权' }
  }
  if (!res.ok) {
    clearPending()
    const mapped = mapExchangeError(res)
    return failWebAuth(mapped.errorCode, mapped.errorMsg)
  }
  const data = res.data
  if (!data || typeof data.key !== 'string' || !data.key) {
    clearPending()
    return failWebAuth('EXCHANGE_FAILED', '调度中心没有返回密钥，请重新授权')
  }
  const credential = {
    key: data.key,
    baseUrl,
    email: typeof data.email === 'string' ? data.email : undefined,
    role: typeof data.role === 'string' ? data.role : undefined
  }
  const status = await verifyRoanIdentity(baseUrl, { ...credential, source: 'keychain' })
  if (pending !== session) {
    return { ok: false, title: '授权已取消', message: '请重新授权' }
  }
  if (!status.me) {
    clearPending()
    return failWebAuth('PROFILE_FAILED', '无法确认调度中心身份，请检查网络后重新登录')
  }
  try {
    credentialWrite = saveRoanKey(credential)
    await credentialWrite
    writeRoanSettings({ baseUrl, lastProject: undefined })
  } catch {
    return failWebAuth('KEYCHAIN_FAILED', '无法保存授权信息，请检查系统钥匙串及设置目录')
  } finally {
    credentialWrite = null
    clearPending()
  }
  lastSuccessAt = Date.now()
  broadcastAuth(status)
  lastResult = null
  broadcastWebAuthResult({ ok: true, auth: status })
  return { ok: true, title: '已登录，可以回到 ROAN IDE', message: '已登录，可以回到 ROAN IDE' }
}

function scheduleExpiry(session: PendingAuth): void {
  session.expiryTimer = setTimeout(() => {
    if (pending === session && !session.completing) {
      clearPending()
      rememberResult({
        ok: false,
        errorCode: 'AUTH_TIMEOUT',
        errorMsg: '网页授权已超时，请重新点击「网页授权」'
      })
    }
  }, STATE_TTL_MS)
  session.expiryTimer.unref?.()
}

async function openAuthUrl(url: string): Promise<{ ok: true } | { ok: false; errorMsg: string }> {
  if (process.env.ROAN_WEB_AUTH_NO_BROWSER === '1') {
    // 自动化验收专用：不弹出系统浏览器，只返回打开地址供测试走服务端授权。
    return { ok: true }
  }
  try {
    await shell.openExternal(url)
    return { ok: true }
  } catch {
    return { ok: false, errorMsg: '无法打开系统浏览器' }
  }
}

function buildConnectUrl(baseUrl: string, state: string, redirect: string): string {
  return `${baseUrl}/admin/connect/ide?state=${encodeURIComponent(state)}&redirect=${encodeURIComponent(redirect)}`
}

export async function startRoanWebAuth(
  rawBaseUrl?: string,
  options?: { loopback?: boolean }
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
  if (process.env.ROAN_SCHEDULER_URL && roanBaseUrl() !== baseUrl) {
    return { ok: false, errorCode: 'SERVER_OVERRIDE', errorMsg: '调度中心地址已由环境变量指定' }
  }
  if (pending?.completing) {
    return { ok: false, errorMsg: '正在完成授权，请稍候' }
  }
  const wantLoopback = options?.loopback === true
  const reuse =
    wantLoopback &&
    pending !== null &&
    pending.expiresAt > Date.now() &&
    !pending.completing &&
    pending.baseUrl === baseUrl &&
    !pending.loopbackClosed &&
    Boolean(pending.server)
  let session = pending
  if (!reuse) {
    clearPending()
    session = createSession(baseUrl)
    pending = session
    persistPending(session)
    if (wantLoopback) {
      await startLoopback(session, processCallback)
    }
    if (pending !== session) {
      closeLoopback(session)
      return { ok: false, errorCode: 'AUTH_CANCELLED' }
    }
    scheduleExpiry(session)
  }
  if (!session) {
    return { ok: false, errorCode: 'WEB_AUTH_FAILED', errorMsg: '无法开始网页授权' }
  }
  if (wantLoopback && !session.loopbackUrl) {
    return { ok: false, errorCode: 'LOOPBACK_FAILED', errorMsg: '无法启动本机回环监听' }
  }
  const redirect = wantLoopback ? session.loopbackUrl : APP_REDIRECT
  const url = buildConnectUrl(baseUrl, session.state, redirect)
  const opened = await openAuthUrl(url)
  if (pending !== session) {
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
  if (credentialWrite) {
    await credentialWrite.catch(() => undefined)
    return { ok: false, errorCode: 'AUTH_FINALIZING', errorMsg: '授权已进入保存阶段，无法取消' }
  }
  clearPending()
  return { ok: true }
}
