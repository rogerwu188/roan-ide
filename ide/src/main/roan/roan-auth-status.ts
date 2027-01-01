import { rememberLiveIdentity } from './live/live-site'
import { roanRequest } from './roan-http'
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
import {
  activateAccount,
  readAccountSettings,
  ROAN_DEFAULT_SCHEDULER_URL,
  savedAccounts
} from './roan-settings'
import { fetchRoanSiteName } from './roan-sites'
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
      timer = setTimeout(() => resolve(unavailable), 12_000)
    })
  ])
    .catch(() => unavailable)
    .finally(() => clearTimeout(timer))
  if (generation !== executionGeneration() || baseUrl !== roanBaseUrl()) {
    throw new Error(nativeDisabledMessage())
  }
  if (status.source === 'keychain' && status.reviewOwner && status.me?.email) {
    const current = readAccountSettings()
    if (current.activeOwner === undefined && !process.env.ROAN_SCHEDULER_URL) {
      activateAccount({
        owner: status.reviewOwner,
        baseUrl,
        email: status.me.email,
        siteName: status.siteName,
        legacy: true
      })
    } else if (current.activeOwner && current.activeOwner !== status.reviewOwner) {
      status.me = null
      status.reviewOwner = undefined
      status.errorCode = 'UNAUTHORIZED'
    }
  }
  if (!status.me) {
    const saved = readAccountSettings()
    status.resumeOwner =
      saved.activeOwner ?? saved.accounts?.find((account) => account.baseUrl === baseUrl)?.owner
    if (
      !status.configured &&
      saved.activeOwner === undefined &&
      !saved.accounts?.length &&
      !process.env.ROAN_SCHEDULER_URL &&
      baseUrl === ROAN_DEFAULT_SCHEDULER_URL
    ) {
      status.resumeOwner = null
    }
  }
  status.accounts = savedAccounts()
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
  const stored = savedAccounts().find((a) => a.owner === reviewOwner(baseUrl, email))
  const [res, siteName] = await Promise.all([
    getMeWithKey(key, baseUrl),
    stored?.siteName || fetchRoanSiteName(baseUrl)
  ])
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
  const capabilities = identity && (await readPoolCapabilities(identity, key, baseUrl))
  const me = identity
    ? {
        name: identity.name,
        ...capabilities,
        email: identity.email || email,
        role: identity.role,
        role_label: identity.role_label,
        ...(typeof identity.role_label_en === 'string'
          ? { role_label_en: identity.role_label_en }
          : {}),
        via: identity.via
      }
    : null
  const status = {
    configured: true,
    source,
    keyPrefix: null,
    baseUrl,
    me,
    siteName,
    reviewOwner: me ? reviewOwner(baseUrl, me.email) : undefined
  }
  rememberLiveIdentity(status)
  return status
}

// Earlier sites advertise neither feature on /v1/me. Probe with this login only, never by creating work.
async function readPoolCapabilities(
  identity: NonNullable<RoanAuthStatus['me']>,
  key: string,
  baseUrl: string
) {
  if (typeof identity.live_v1 === 'boolean') {
    return { live_v1: identity.live_v1 === true, task_v1: identity.task_v1 === true }
  }
  // Distant sites need longer than a local probe. A timeout here would look like a signed-out user.
  const account = { key, baseUrl, timeoutMs: 8000 }
  const [live, tasks] = await Promise.all([
    roanRequest<{ available: boolean; adapters: { adapter: string; models: string[] }[] }>(
      'GET',
      '/v1/me/live',
      account
    ),
    typeof identity.task_v1 === 'boolean'
      ? undefined
      : roanRequest<{ tasks: unknown[] }>('GET', '/v1/tasks', { ...account, query: { limit: 1 } })
  ])
  return {
    live_v1:
      live.ok &&
      live.data?.available === true &&
      Array.isArray(live.data.adapters) &&
      live.data.adapters.some(
        (item) =>
          (item?.adapter === 'claude_code' || item?.adapter === 'codex') &&
          Array.isArray(item.models)
      ),
    task_v1: identity.task_v1 ?? (tasks?.ok === true && Array.isArray(tasks.data?.tasks))
  }
}
