import { beginControllerAccountChange } from './controller/lifecycle'
import { translateMain } from '../i18n/main-translate'
import { resetNativeExecution } from './roan-execution-session'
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
/** example-change 网页授权：内存中的一次性 state（5 分钟）+ 127.0.0.1 回环监听（2 分钟）+ roan://auth 回调。 */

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
  return {
    ok: false,
    title: translateMain('roan.authorizationIncomplete', 'Authorization incomplete'),
    message,
    errorCode: code
  }
}

export function consumeRoanWebAuthResult(): RoanWebAuthResult | null {
  const result = lastResult
  lastResult = null
  return result
}

function mapExchangeError(res: RoanResponse<unknown>): { errorCode: string; errorMsg: string } {
  const code = res.errorCode ?? ''
  if (code === 'IDE_CODE_EXPIRED') {
    return {
      errorCode: code,
      errorMsg: translateMain(
        'roan.codeExpiredAuthorizeAgainInTheIDE',
        'Code expired. Authorize again in the IDE.'
      )
    }
  }
  if (code === 'IDE_CODE_USED') {
    return {
      errorCode: code,
      errorMsg: translateMain(
        'roan.codeAlreadyUsedAuthorizeAgainInTheIDE',
        'Code already used. Authorize again in the IDE.'
      )
    }
  }
  if (code === 'IDE_CODE_INVALID') {
    return {
      errorCode: code,
      errorMsg: translateMain('roan.invalidCodeAuthorizeAgain', 'Invalid code. Authorize again.')
    }
  }
  if (code === 'CONNECTOR_OWNER_REQUIRED') {
    return {
      errorCode: code,
      errorMsg: translateMain(
        'roan.authorizationFailedThisAccountIsNoLongerA',
        'Authorization failed. This account is no longer a ROAN OS member.'
      )
    }
  }
  if (code === 'NETWORK_ERROR') {
    return {
      errorCode: code,
      errorMsg: translateMain(
        'roan.cantReachROANOSCheckYourConnectionOr',
        'Can’t reach ROAN OS. Check your connection or the server URL.'
      )
    }
  }
  return {
    errorCode: 'EXCHANGE_FAILED',
    errorMsg: translateMain('roan.authorizationFailedTryAgain', 'Authorization failed. Try again.')
  }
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
      return {
        ok: true,
        title: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.'),
        message: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.')
      }
    }
    return failWebAuth(
      'NO_PENDING_AUTH',
      translateMain(
        'roan.noAuthorizationInProgressSelectAuthorizeInBrowser',
        'No authorization in progress. Select Authorize in browser in ROAN IDE.'
      )
    )
  }
  if (session.completing) {
    return {
      ok: true,
      title: translateMain('roan.finishingAuthorization', 'Finishing authorization'),
      message: translateMain(
        'roan.finishingAuthorizationPleaseWait',
        'Finishing authorization. Please wait.'
      )
    }
  }
  if (session.expiresAt <= Date.now()) {
    clearPending()
    return failWebAuth(
      'AUTH_EXPIRED',
      translateMain(
        'roan.sessionExpiredSelectAuthorizeInBrowserAgainIn',
        'Session expired. Select Authorize in browser again in ROAN IDE.'
      )
    )
  }
  if (!params.state || params.state !== session.state) {
    // state 不一致时不消费当前会话（可能是旧标签页的回调），只提示重新授权。
    const message = translateMain(
      'roan.stateMismatchSelectAuthorizeInBrowserAgainIn',
      'State mismatch. Select Authorize in browser again in ROAN IDE.'
    )
    rememberResult({ ok: false, errorCode: 'STATE_MISMATCH', errorMsg: message })
    return {
      ok: false,
      title: translateMain('roan.couldntVerifyAuthorization', 'Couldn’t verify authorization'),
      message,
      errorCode: 'STATE_MISMATCH'
    }
  }
  if (params.error) {
    clearPending()
    if (params.error === 'access_denied') {
      return failWebAuth(
        'ACCESS_DENIED',
        translateMain('roan.browserAuthorizationCanceled', 'Browser authorization canceled')
      )
    }
    return failWebAuth(
      'WEB_AUTH_ERROR',
      translateMain(
        'roan.browserAuthorizationFailedTryAgain',
        'Browser authorization failed. Try again.'
      )
    )
  }
  const code = params.code.trim()
  if (!code.startsWith('eci_')) {
    clearPending()
    return failWebAuth(
      'IDE_CODE_INVALID',
      translateMain(
        'roan.invalidCodeSelectAuthorizeInBrowserAgainIn',
        'Invalid code. Select Authorize in browser again in ROAN IDE.'
      )
    )
  }
  pending = session
  session.completing = true
  const baseUrl = session.baseUrl
  const res = await exchangeConnectCode(code, baseUrl)
  if (pending !== session) {
    return {
      ok: false,
      title: translateMain('roan.authorizationCanceled', 'Authorization canceled'),
      message: translateMain('roan.authorizeAgain', 'Authorize again')
    }
  }
  if (!res.ok) {
    clearPending()
    const mapped = mapExchangeError(res)
    return failWebAuth(mapped.errorCode, mapped.errorMsg)
  }
  const data = res.data
  if (!data || typeof data.key !== 'string' || !data.key) {
    clearPending()
    return failWebAuth(
      'EXCHANGE_FAILED',
      translateMain(
        'roan.roanOSReturnedNoKeyAuthorizeAgain',
        'ROAN OS returned no key. Authorize again.'
      )
    )
  }
  const credential = {
    key: data.key,
    baseUrl,
    email: typeof data.email === 'string' ? data.email : undefined,
    role: typeof data.role === 'string' ? data.role : undefined
  }
  const status = await verifyRoanIdentity(baseUrl, { ...credential, source: 'keychain' })
  if (pending !== session) {
    return {
      ok: false,
      title: translateMain('roan.authorizationCanceled', 'Authorization canceled'),
      message: translateMain('roan.authorizeAgain', 'Authorize again')
    }
  }
  if (!status.me) {
    clearPending()
    return failWebAuth(
      'PROFILE_FAILED',
      translateMain(
        'roan.cantVerifyYourROANOSAccountCheckYour',
        'Can’t verify your ROAN OS account. Check your connection and sign in again.'
      )
    )
  }
  const finishAccountChange = beginControllerAccountChange()
  try {
    credentialWrite = saveRoanKey(credential)
    await credentialWrite
    resetNativeExecution()
    writeRoanSettings({ baseUrl, lastProject: undefined })
  } catch {
    return failWebAuth(
      'KEYCHAIN_FAILED',
      translateMain(
        'roan.cantSaveCredentialsCheckTheSystemKeychainAnd',
        'Can’t save credentials. Check the system keychain and settings folder.'
      )
    )
  } finally {
    finishAccountChange()
    credentialWrite = null
    clearPending()
  }
  lastSuccessAt = Date.now()
  broadcastAuth(status)
  lastResult = null
  broadcastWebAuthResult({ ok: true, auth: status })
  return {
    ok: true,
    title: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.'),
    message: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.')
  }
}

function scheduleExpiry(session: PendingAuth): void {
  session.expiryTimer = setTimeout(() => {
    if (pending === session && !session.completing) {
      clearPending()
      rememberResult({
        ok: false,
        errorCode: 'AUTH_TIMEOUT',
        errorMsg: translateMain(
          'roan.authorizationTimedOutSelectAuthorizeInBrowserAgain',
          'Authorization timed out. Select Authorize in browser again.'
        )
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
    return {
      ok: false,
      errorMsg: translateMain('roan.cantOpenTheDefaultBrowser', 'Can’t open the default browser')
    }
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
    return {
      ok: false,
      errorCode: 'SERVER_OVERRIDE',
      errorMsg: translateMain(
        'roan.anEnvironmentVariableSetsTheROANOSURL',
        'An environment variable sets the ROAN OS URL'
      )
    }
  }
  if (pending?.completing) {
    return {
      ok: false,
      errorMsg: translateMain(
        'roan.finishingAuthorizationPleaseWait',
        'Finishing authorization. Please wait.'
      )
    }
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
