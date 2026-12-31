import { translateMain } from '../i18n/main-translate'
import type { RoanWebAuthResult } from '../../shared/roan/types'
import type { RoanResponse } from './roan-client'
import { broadcastWebAuthResult } from './roan-auth-status'
import {
  clearPersistedPending,
  closeLoopback,
  readPersistedPending,
  STATE_TTL_MS,
  type PendingAuth,
  type WebAuthOutcome
} from './roan-auth-session'

export const flow = {
  pending: null as PendingAuth | null,
  credentialWrite: null as Promise<void> | null,
  lastResult: null as RoanWebAuthResult | null,
  lastSuccessAt: 0
}

export function clearPending(): void {
  const session = flow.pending
  flow.pending = null
  if (session) {
    if (session.expiryTimer) {
      clearTimeout(session.expiryTimer)
      session.expiryTimer = null
    }
    closeLoopback(session)
  }
  clearPersistedPending()
}

export function rememberResult(result: RoanWebAuthResult, broadcast = true): void {
  flow.lastResult = result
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
  const result = flow.lastResult
  flow.lastResult = null
  return result
}

export function mapExchangeError(res: RoanResponse<unknown>): {
  errorCode: string
  errorMsg: string
} {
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

export function currentSession(): PendingAuth | null {
  if (flow.pending) {
    return flow.pending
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

export function scheduleExpiry(session: PendingAuth): void {
  session.expiryTimer = setTimeout(() => {
    if (flow.pending === session && !session.completing) {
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
