import { MEMBER_QUOTA_EXHAUSTED, quotaResponse } from '../../shared/roan/member-quota'
import { isDispatchError, serviceError, serviceText } from '../../shared/roan/service-copy'
import { mainI18n, translateMain } from '../i18n/main-translate'
import type { RoanMe, RoanProjectOption } from '../../shared/roan/types'
import { schedulerOrigin } from '../../shared/roan/scheduler-url'
import { reviewOwner } from './roan-review-comments'
import { loadRoanKey, redactKey } from './roan-keychain'
import { readRoanBaseUrl, readRoanSettings, resolveRoanBaseUrl } from './roan-settings'

const REQUEST_TIMEOUT_MS = 20_000

export type RoanResponse<T> = {
  ok: boolean
  status: number
  data?: T
  errorCode?: string
  errorMsg?: string
  projects?: RoanProjectOption[]
}

export function roanBaseUrl(): string {
  return resolveRoanBaseUrl(readRoanSettings())
}

function buildUrl(
  path: string,
  baseUrl: string,
  query?: Record<string, string | number | undefined | null>
): string {
  const base = baseUrl.replace(/\/+$/, '')
  const url = new URL(path, `${base}/`)
  if (
    !schedulerOrigin(base) ||
    url.origin !== schedulerOrigin(base) ||
    url.username ||
    url.password
  ) {
    throw new Error('Invalid site request')
  }
  if (query) {
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== '') {
        url.searchParams.set(k, String(v))
      }
    }
  }
  return url.toString()
}

function extractError(
  body: unknown,
  status: number
): { errorCode?: string; errorMsg?: string; projects?: RoanProjectOption[] } {
  if (!body || typeof body !== 'object') {
    return {
      errorCode: status === 401 ? 'UNAUTHORIZED' : `HTTP_${status}`,
      errorMsg: translateMain('roan.roanOSReturned', 'ROAN OS returned {{value0}}', {
        value0: status
      })
    }
  }
  const quota = quotaResponse(status, body, mainI18n.language)
  if (quota) {
    return { errorCode: MEMBER_QUOTA_EXHAUSTED, errorMsg: quota }
  }
  const b = body as Record<string, unknown>
  const detail =
    b.detail && typeof b.detail === 'object' && !Array.isArray(b.detail)
      ? (b.detail as Record<string, unknown>)
      : b
  const errorCode =
    (typeof detail.error_code === 'string' && detail.error_code) ||
    (typeof b.error_code === 'string' && b.error_code) ||
    (status === 401 ? 'UNAUTHORIZED' : `HTTP_${status}`)
  let errorMsg =
    (isDispatchError(errorCode) &&
      (serviceText(detail, 'error_msg', 'zh') || serviceText(b, 'error_msg', 'zh'))) ||
    serviceError(errorCode, translateMain) ||
    serviceText(detail, 'error_msg', mainI18n.language) ||
    serviceText(detail, 'message', mainI18n.language) ||
    serviceText(b, 'error_msg', mainI18n.language) ||
    serviceText(b, 'message', mainI18n.language) ||
    serviceText(b, 'detail', mainI18n.language) ||
    (Array.isArray(b.detail) ? serviceText(b.detail[0], 'msg', mainI18n.language) : '')
  if (!errorMsg) {
    errorMsg =
      status === 401
        ? translateMain('roan.invalidOrExpiredPersonalKey', 'Invalid or expired personal key')
        : translateMain('roan.roanOSReturned', 'ROAN OS returned {{value0}}', { value0: status })
  }
  const projectsRaw = detail.projects ?? b.projects
  const projects = Array.isArray(projectsRaw)
    ? projectsRaw.map((p) =>
        typeof p === 'string'
          ? ({ project: p, name: p } as RoanProjectOption)
          : (p as RoanProjectOption)
      )
    : undefined
  return { errorCode, errorMsg, projects }
}

export async function roanRequest<T>(
  method: 'GET' | 'POST' | 'PATCH' | 'DELETE',
  path: string,
  options: {
    key?: string | null
    baseUrl?: string
    body?: unknown
    query?: Record<string, string | number | undefined | null>
    timeoutMs?: number
  } = {}
): Promise<RoanResponse<T>> {
  const baseUrl = options.baseUrl || roanBaseUrl()
  let key = options.key ?? null
  if (key === null && options.key === undefined) {
    key = (await loadRoanKey(baseUrl)).key
  }
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (mainI18n.language) {
    headers['X-AR-Lang'] = mainI18n.language
  }
  if (key) {
    headers.Authorization = `Bearer ${key}`
  }
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }
  let res: Response
  let text: string
  try {
    res = await fetch(buildUrl(path, baseUrl, options.query), {
      redirect: 'error',
      method,
      headers,
      ...((method === 'POST' || method === 'PATCH') && options.body !== undefined
        ? { body: JSON.stringify(options.body) }
        : {}),
      signal: AbortSignal.timeout(options.timeoutMs ?? REQUEST_TIMEOUT_MS)
    })
    text = await res.text()
  } catch (error) {
    const message = redactKey(error instanceof Error ? error.message : String(error), key)
    return {
      ok: false,
      status: 0,
      errorCode: 'NETWORK_ERROR',
      errorMsg: translateMain('roan.cantReachROANOS', 'Can’t reach ROAN OS ({{value0}}).', {
        value0: message
      })
    }
  }
  let parsed: unknown = undefined
  if (text) {
    try {
      parsed = JSON.parse(text)
    } catch {
      parsed = undefined
    }
  }
  if (!res.ok) {
    const failure = extractError(parsed, res.status)
    if (failure.errorMsg) {
      failure.errorMsg = redactKey(failure.errorMsg, key)
    }
    return { ok: false, status: res.status, ...failure }
  }
  return { ok: true, status: res.status, data: parsed as T }
}

/** 用给定密钥校验登录身份（GET /v1/me），不落盘、不记日志。 */
export async function getMeWithKey(key: string, baseUrl?: string): Promise<RoanResponse<RoanMe>> {
  return roanRequest<RoanMe>('GET', '/v1/me', { key, baseUrl, timeoutMs: 3_000 })
}

export async function currentReviewOwner(
  baseUrl?: string,
  credentials?: Awaited<ReturnType<typeof loadRoanKey>>
): Promise<string | undefined> {
  baseUrl ??= await readRoanBaseUrl()
  const { key, email } = credentials ?? (await loadRoanKey(baseUrl))
  if (!key) {
    return undefined
  }
  if (email) {
    return reviewOwner(baseUrl, email)
  }
  const identity = await getMeWithKey(key, baseUrl)
  return identity.ok ? reviewOwner(baseUrl, identity.data?.email) : undefined
}

export async function getMe(): Promise<RoanResponse<RoanMe>> {
  return roanRequest<RoanMe>('GET', '/v1/me')
}
