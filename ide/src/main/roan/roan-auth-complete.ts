import { beginControllerAccountChange } from './controller/lifecycle'
import { translateMain } from '../i18n/main-translate'
import { markSiteSwitch } from './live/live-site-exit'
import {
  executionSignal,
  executionGeneration,
  resetNativeExecution
} from './roan-execution-session'
import type { RoanActionResult } from '../../shared/roan/types'
import { exchangeConnectCode } from './roan-client'
import { loadRoanKey, saveRoanKey } from './roan-keychain'
import { closeTaskStreams } from './roan-task-stream-ipc'
import { schedulerOrigin } from '../../shared/roan/scheduler-url'
import { activateAccount, savedAccounts, readAccountSettings } from './roan-settings'
import { broadcastAuth, broadcastWebAuthResult, verifyRoanIdentity } from './roan-auth-status'
import type { CallbackParams, WebAuthOutcome } from './roan-auth-session'
import {
  flow,
  clearPending,
  rememberResult,
  failWebAuth,
  mapExchangeError,
  currentSession
} from './roan-auth-pending'

export async function processCallback(params: CallbackParams): Promise<WebAuthOutcome> {
  const session = currentSession()
  if (!session) {
    if (Date.now() - flow.lastSuccessAt < 60_000) {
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
  flow.pending = session
  session.completing = true
  const baseUrl = session.baseUrl
  const res = await exchangeConnectCode(code, baseUrl)
  if (flow.pending !== session) {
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
  if (
    data.base_url !== undefined &&
    (typeof data.base_url !== 'string' || schedulerOrigin(data.base_url) !== baseUrl)
  ) {
    clearPending()
    return failWebAuth(
      'ISSUER_MISMATCH',
      translateMain('roan.authorizationFailedTryAgain', 'Authorization failed. Try again.')
    )
  }
  const credential = {
    key: data.key,
    baseUrl,
    email: typeof data.email === 'string' ? data.email : undefined,
    role: typeof data.role === 'string' ? data.role : undefined
  }
  const status = await verifyRoanIdentity(baseUrl, { ...credential, source: 'keychain' })
  if (flow.pending !== session) {
    return {
      ok: false,
      title: translateMain('roan.authorizationCanceled', 'Authorization canceled'),
      message: translateMain('roan.authorizeAgain', 'Authorize again')
    }
  }
  if (!status.me?.email || !status.reviewOwner) {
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
    flow.credentialWrite = saveRoanKey({ ...credential, email: status.me.email })
    await flow.credentialWrite
    const previous = readAccountSettings().activeOwner
    activateAccount({
      owner: status.reviewOwner,
      baseUrl,
      email: status.me.email,
      siteName: status.siteName
    })
    closeTaskStreams()
    if (previous && previous !== status.reviewOwner) markSiteSwitch(executionSignal())
    resetNativeExecution()
    status.accounts = savedAccounts()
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
    flow.credentialWrite = null
    clearPending()
  }
  flow.lastSuccessAt = Date.now()
  broadcastAuth(status)
  flow.lastResult = null
  broadcastWebAuthResult({ ok: true, auth: status })
  return {
    ok: true,
    title: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.'),
    message: translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.')
  }
}

export async function switchRoanAccount(owner: string): Promise<RoanActionResult> {
  const settings = readAccountSettings()
  const account = settings.accounts?.find((a) => a.owner === owner && !a.signedOut)
  if (
    !account ||
    flow.credentialWrite ||
    flow.pending?.completing ||
    (process.env.ROAN_SCHEDULER_URL && settings.baseUrl !== account.baseUrl)
  ) {
    return { ok: false }
  }
  clearPending()
  const generation = executionGeneration()
  const credentials = await loadRoanKey(account.baseUrl, owner)
  const status = await verifyRoanIdentity(account.baseUrl, credentials)
  if (
    generation !== executionGeneration() ||
    flow.credentialWrite ||
    flow.pending ||
    status.reviewOwner !== owner
  ) {
    return { ok: false }
  }
  const finish = beginControllerAccountChange()
  try {
    activateAccount({ ...account, siteName: status.siteName })
    closeTaskStreams()
    if (settings.activeOwner !== owner) markSiteSwitch(executionSignal())
    resetNativeExecution()
    broadcastAuth({ ...status, accounts: savedAccounts() })
    return { ok: true }
  } finally {
    finish()
  }
}
