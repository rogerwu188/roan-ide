import type {
  RoanEventsResponse,
  RoanMe,
  RoanProjectOption,
  RoanReceiptEvent,
  RoanRepoInfo,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent,
  RoanTaskListResponse,
  RoanWorker,
  RoanWorkersResponse
} from '../../shared/roan/types'
import { loadRoanKey, redactKey } from './roan-keychain'
import { readRoanSettings, resolveRoanBaseUrl } from './roan-settings'
import { readRepoInfo } from './roan-git'

const REQUEST_TIMEOUT_MS = 20_000

export interface RoanResponse<T> {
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
  query?: Record<string, string | number | undefined | null>,
  baseUrl?: string
): string {
  const base = (baseUrl || roanBaseUrl()).replace(/\/+$/, '')
  const url = new URL(path, `${base}/`)
  if (query) {
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== '') {
        url.searchParams.set(k, String(v))
      }
    }
  }
  return url.toString()
}

function extractError(body: unknown, status: number): { errorCode?: string; errorMsg?: string; projects?: RoanProjectOption[] } {
  if (!body || typeof body !== 'object') {
    return { errorCode: status === 401 ? 'UNAUTHORIZED' : `HTTP_${status}`, errorMsg: `调度中心返回 ${status}` }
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
    (typeof detail.error_msg === 'string' && detail.error_msg) ||
    (typeof detail.message === 'string' && detail.message) ||
    (typeof b.error_msg === 'string' && b.error_msg) ||
    (Array.isArray(b.detail) && typeof (b.detail[0] as { msg?: string })?.msg === 'string'
      ? String((b.detail[0] as { msg?: string }).msg)
      : '')
  if (!errorMsg) {
    errorMsg = status === 401 ? '个人密钥无效或已失效' : `调度中心返回 ${status}`
  }
  const projectsRaw = detail.projects ?? b.projects
  const projects = Array.isArray(projectsRaw)
    ? projectsRaw.map((p) =>
        typeof p === 'string' ? ({ project: p, name: p } as RoanProjectOption) : (p as RoanProjectOption)
      )
    : undefined
  return { errorCode, errorMsg, projects }
}

async function roanRequest<T>(
  method: 'GET' | 'POST',
  path: string,
  options: {
    key?: string | null
    baseUrl?: string
    body?: unknown
    query?: Record<string, string | number | undefined | null>
    timeoutMs?: number
  } = {}
): Promise<RoanResponse<T>> {
  let key = options.key ?? null
  if (key === null && options.key === undefined) {
    key = (await loadRoanKey()).key
  }
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (key) {
    headers.Authorization = `Bearer ${key}`
  }
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }
  let res: Response
  try {
    res = await fetch(buildUrl(path, options.query, options.baseUrl), {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: AbortSignal.timeout(options.timeoutMs ?? REQUEST_TIMEOUT_MS)
    })
  } catch (error) {
    const message = redactKey(error instanceof Error ? error.message : String(error), key)
    return { ok: false, status: 0, errorCode: 'NETWORK_ERROR', errorMsg: `无法连接调度中心：${message}` }
  }
  let parsed: unknown = undefined
  const text = await res.text()
  if (text) {
    try {
      parsed = JSON.parse(text)
    } catch {
      parsed = undefined
    }
  }
  if (!res.ok) {
    return { ok: false, status: res.status, ...extractError(parsed, res.status) }
  }
  return { ok: true, status: res.status, data: parsed as T }
}

/** 用给定密钥校验登录身份（GET /v1/me），不落盘、不记日志。 */
export async function getMeWithKey(key: string, baseUrl?: string): Promise<RoanResponse<RoanMe>> {
  return roanRequest<RoanMe>('GET', '/v1/me', { key, baseUrl })
}

export async function getMe(): Promise<RoanResponse<RoanMe>> {
  return roanRequest<RoanMe>('GET', '/v1/me')
}

export async function listProjects(): Promise<RoanResponse<{ projects: RoanProjectOption[] }>> {
  return roanRequest<{ projects: RoanProjectOption[] }>('GET', '/v1/projects')
}

/** 新建项目：POST /v1/projects {name}，返回 {name, display_name, ...}（中文名会得到 p-xxxx 键）。 */
export async function createProject(name: string): Promise<RoanResponse<RoanProjectOption>> {
  return roanRequest<RoanProjectOption>('POST', '/v1/projects', { body: { name } })
}

/** 派单：写死调用 POST /v1/tasks，不经过本机 AI。 */
export async function submitTask(input: RoanSubmitInput): Promise<RoanSubmitResult> {
  const keyInfo = await loadRoanKey()
  if (!keyInfo.key) {
    return { ok: false, errorCode: 'ROAN_NOT_LOGGED_IN', errorMsg: '请先登录 ROAN 调度中心（粘贴个人密钥）' }
  }
  if (!input.prompt?.trim()) {
    return { ok: false, errorCode: 'EMPTY_PROMPT', errorMsg: '请填写任务说明' }
  }
  let repo = input.repo?.trim() || undefined
  let baseRef = input.baseRef?.trim() || undefined
  if ((!repo || !baseRef) && input.cwd) {
    const info: RoanRepoInfo = await readRepoInfo(input.cwd)
    if (info.ok) {
      repo ||= info.repo
      baseRef ||= info.branch
    }
  }
  const body: Record<string, unknown> = {
    prompt: input.prompt,
    client: 'desktop',
    client_app: 'ROAN IDE',
    source: 'api'
  }
  if (input.title?.trim()) body.title = input.title.trim()
  if (repo) body.repo = repo
  if (baseRef) body.base_ref = baseRef
  if (input.project?.trim()) body.project = input.project.trim()
  if (input.continueFrom?.trim()) body.continue_from = input.continueFrom.trim()
  if (input.idempotencyKey?.trim()) body.idempotency_key = input.idempotencyKey.trim()

  const res = await roanRequest<RoanTask & { created?: boolean }>('POST', '/v1/tasks', {
    key: keyInfo.key,
    body
  })
  if (!res.ok) {
    return {
      ok: false,
      errorCode: res.errorCode,
      errorMsg: res.errorMsg,
      projects: res.projects,
      status: res.status
    }
  }
  const data = res.data ?? ({} as RoanTask & { created?: boolean })
  return { ok: true, task: data, created: data.created !== false }
}

export async function listTasks(options: { limit?: number; status?: string; project?: string } = {}): Promise<
  RoanResponse<RoanTaskListResponse>
> {
  return roanRequest<RoanTaskListResponse>('GET', '/v1/tasks', {
    query: { limit: options.limit ?? 50, status: options.status, project: options.project }
  })
}

export async function getTask(taskId: string): Promise<RoanResponse<RoanTaskDetail>> {
  return roanRequest<RoanTaskDetail>('GET', `/v1/tasks/${encodeURIComponent(taskId)}`)
}

/** 回执/指令流：GET /v1/events（个人密钥的回执页）。 */
export async function listEvents(options: { since?: string; limit?: number } = {}): Promise<
  RoanResponse<RoanEventsResponse>
> {
  return roanRequest<RoanEventsResponse>('GET', '/v1/events', {
    query: { since: options.since, limit: options.limit ?? 200 }
  })
}

/** 任务进度：GET /v1/tasks/{id}/events/recent（JSON 快照）。 */
export async function getTaskEvents(
  taskId: string,
  limit = 50
): Promise<RoanResponse<{ events: RoanTaskEvent[]; status?: string }>> {
  return roanRequest<{ events: RoanTaskEvent[]; status?: string }>(
    'GET',
    `/v1/tasks/${encodeURIComponent(taskId)}/events/recent`,
    { query: { limit } }
  )
}

/** 算力池只读视图：GET /v1/workers。 */
export async function listWorkers(): Promise<RoanResponse<RoanWorkersResponse>> {
  return roanRequest<RoanWorkersResponse>('GET', '/v1/workers')
}

export async function cancelTask(taskId: string): Promise<RoanResponse<RoanTask>> {
  return roanRequest<RoanTask>('POST', `/v1/tasks/${encodeURIComponent(taskId)}/cancel`, { body: {} })
}

export function receiptsOf(events: RoanReceiptEvent[], taskId?: string): RoanReceiptEvent[] {
  if (!taskId) return events
  return events.filter((e) => e.task_id === taskId)
}

export function workersOf(res: RoanResponse<RoanWorkersResponse>): RoanWorker[] {
  return res.data?.workers ?? []
}

export interface RoanConnectExchange {
  key: string
  email?: string
  base_url?: string
}

/** STD-85 网页授权：一次性授权码换个人密钥（不需要登录；授权码即凭据）。 */
export async function exchangeConnectCode(
  code: string,
  baseUrl?: string
): Promise<RoanResponse<RoanConnectExchange>> {
  return roanRequest<RoanConnectExchange>('POST', '/v1/connect/ide/exchange', {
    key: '',
    baseUrl,
    body: { code }
  })
}
