import type {
  RoanCreateProjectOptions,
  RoanEventsResponse,
  RoanMe,
  RoanProjectOption,
  RoanReceiptEvent,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent,
  RoanTaskListResponse,
  RoanWorker,
  RoanWorkersResponse
} from '../../shared/roan/types'
import { reviewOwner } from './roan-review-comments'
import { loadRoanKey, redactKey } from './roan-keychain'
import { readRoanSettings, resolveRoanBaseUrl } from './roan-settings'
import { taskRepositoryFields } from '../../shared/roan/task-repository'
import {
  ATTACHMENT_ID_RE,
  MAX_DRAFT_FILES,
  checkAttachmentsForSubmit,
  markDraftSubmitted
} from './roan-chat-drafts'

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

function extractError(
  body: unknown,
  status: number
): { errorCode?: string; errorMsg?: string; projects?: RoanProjectOption[] } {
  if (!body || typeof body !== 'object') {
    return {
      errorCode: status === 401 ? 'UNAUTHORIZED' : `HTTP_${status}`,
      errorMsg: `调度中心返回 ${status}`
    }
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
        typeof p === 'string'
          ? ({ project: p, name: p } as RoanProjectOption)
          : (p as RoanProjectOption)
      )
    : undefined
  return { errorCode, errorMsg, projects }
}

export async function roanRequest<T>(
  method: 'GET' | 'POST' | 'DELETE',
  path: string,
  options: {
    key?: string | null
    baseUrl?: string
    body?: unknown
    query?: Record<string, string | number | undefined | null>
    timeoutMs?: number
  } = {}
): Promise<RoanResponse<T>> {
  const baseUrl = options.baseUrl ?? roanBaseUrl()
  let key = options.key ?? null
  if (key === null && options.key === undefined) {
    key = (await loadRoanKey(baseUrl)).key
  }
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (key) {
    headers.Authorization = `Bearer ${key}`
  }
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }
  let res: Response
  let text: string
  try {
    res = await fetch(buildUrl(path, options.query, baseUrl), {
      redirect: 'error',
      method,
      headers,
      ...(method === 'POST' && options.body !== undefined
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
      errorMsg: `无法连接调度中心：${message}`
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
  return roanRequest<RoanMe>('GET', '/v1/me', { key, baseUrl })
}

export async function currentReviewOwner(
  baseUrl = roanBaseUrl(),
  credentials?: Awaited<ReturnType<typeof loadRoanKey>>
): Promise<string | undefined> {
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

export async function listProjects(): Promise<RoanResponse<{ projects: RoanProjectOption[] }>> {
  return roanRequest<{ projects: RoanProjectOption[] }>('GET', '/v1/projects')
}

/**
 * 新建项目：POST /v1/projects，返回 {name, display_name, ...}（中文名会得到 p-xxxx 键）。
 * 传入 options 时与调度中心网页首次引导一致：{name, default_adapter, dispatch_mode: 'pool'}。
 */
export async function createProject(
  name: string,
  options?: RoanCreateProjectOptions
): Promise<RoanResponse<RoanProjectOption>> {
  const body =
    options === undefined
      ? { name }
      : { name, default_adapter: options.defaultAdapter ?? '', dispatch_mode: 'pool' }
  return roanRequest<RoanProjectOption>('POST', '/v1/projects', { body })
}

/** 关联仓库：POST /v1/projects/{name}/repos {repo}（owner/name 或克隆地址）。 */
export async function addProjectRepo(
  project: string,
  repo: string
): Promise<RoanResponse<RoanProjectOption>> {
  return roanRequest<RoanProjectOption>(
    'POST',
    `/v1/projects/${encodeURIComponent(project)}/repos`,
    { body: { repo } }
  )
}

/** 派单：写死调用 POST /v1/tasks，不经过本机 AI。 */
export async function submitTask(input: RoanSubmitInput): Promise<RoanSubmitResult> {
  const baseUrl = roanBaseUrl()
  const keyInfo = await loadRoanKey(baseUrl)
  if (!keyInfo.key) {
    return { ok: false, errorCode: 'ROAN_NOT_LOGGED_IN', errorMsg: '请先登录 ROAN 调度中心' }
  }
  if (
    input.expectedOwner !== undefined &&
    (!input.expectedOwner || input.expectedOwner !== (await currentReviewOwner(baseUrl, keyInfo)))
  ) {
    return {
      ok: false,
      errorCode: 'ROAN_ACCOUNT_CHANGED',
      errorMsg: '登录账号已变更，请重新打开任务'
    }
  }
  if (!input.prompt?.trim()) {
    return { ok: false, errorCode: 'EMPTY_PROMPT', errorMsg: '请填写任务说明' }
  }
  let attachmentIds: string[] = []
  let attachmentDraft: string | undefined
  if (input.attachments !== undefined) {
    if (
      !Array.isArray(input.attachments) ||
      input.attachments.length > MAX_DRAFT_FILES ||
      input.attachments.some((id) => typeof id !== 'string' || !ATTACHMENT_ID_RE.test(id))
    ) {
      return { ok: false, errorCode: 'BAD_ATTACHMENTS', errorMsg: '附件列表无效，请重新添加附件' }
    }
    attachmentIds = [...new Set(input.attachments)]
  }
  if (attachmentIds.length) {
    // 附件只认本机本账号本项目上传过的草稿：换账号、切项目、误传 ID 都在发单前拦下。
    const owner =
      input.expectedOwner !== undefined
        ? input.expectedOwner
        : await currentReviewOwner(baseUrl, keyInfo)
    if (!owner) {
      return {
        ok: false,
        errorCode: 'ROAN_ACCOUNT_CHANGED',
        errorMsg: '登录账号已变更，请重新打开任务'
      }
    }
    const checked = checkAttachmentsForSubmit(attachmentIds, {
      baseUrl,
      owner,
      project: input.project?.trim() ?? ''
    })
    if (!checked.ok) {
      return { ok: false, errorCode: checked.errorCode, errorMsg: checked.errorMsg }
    }
    attachmentDraft = checked.draftId
  }
  const repository = taskRepositoryFields(input)
  if (!repository) {
    return {
      ok: false,
      errorCode: 'BAD_REPO',
      errorMsg: '请填写 GitHub 仓库 owner/name 或不含凭据的克隆地址'
    }
  }
  const body: Record<string, unknown> = {
    ...repository,
    prompt: input.prompt,
    client: 'desktop',
    client_app: 'ROAN IDE',
    source: 'api'
  }
  if (input.title?.trim()) {
    body.title = input.title.trim()
  }
  if (input.project?.trim()) {
    body.project = input.project.trim()
  }
  if (input.continueFrom?.trim()) {
    body.continue_from = input.continueFrom.trim()
  }
  if (input.idempotencyKey?.trim()) {
    body.idempotency_key = input.idempotencyKey.trim()
  }
  if (attachmentIds.length) {
    body.attachments = attachmentIds
  }

  const res = await roanRequest<RoanTask & { created?: boolean }>('POST', '/v1/tasks', {
    baseUrl,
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
  if (attachmentDraft) {
    markDraftSubmitted(attachmentDraft)
  }
  return { ok: true, task: data, created: data.created !== false }
}

export async function listTasks(
  options: { limit?: number; status?: string; project?: string } = {}
): Promise<RoanResponse<RoanTaskListResponse>> {
  return roanRequest<RoanTaskListResponse>('GET', '/v1/tasks', {
    query: { limit: options.limit ?? 50, status: options.status, project: options.project }
  })
}

export async function getTask(taskId: string): Promise<RoanResponse<RoanTaskDetail>> {
  return roanRequest<RoanTaskDetail>('GET', `/v1/tasks/${encodeURIComponent(taskId)}`)
}

/** 回执/指令流：GET /v1/events（个人密钥的回执页）。 */
export async function listEvents(
  options: { since?: string; limit?: number } = {}
): Promise<RoanResponse<RoanEventsResponse>> {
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
  return roanRequest<RoanTask>('POST', `/v1/tasks/${encodeURIComponent(taskId)}/cancel`, {
    body: {}
  })
}

export function receiptsOf(events: RoanReceiptEvent[], taskId?: string): RoanReceiptEvent[] {
  if (!taskId) {
    return events
  }
  return events.filter((e) => e.task_id === taskId)
}

export function workersOf(res: RoanResponse<RoanWorkersResponse>): RoanWorker[] {
  return res.data?.workers ?? []
}

export type RoanConnectExchange = {
  key: string
  email?: string
  role?: string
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

/** 调度中心签发的上传方式：一次 PUT，或分片（每片再申请地址）。 */
export type RoanAttachmentUpload = {
  method?: string
  url?: string
  headers?: Record<string, string>
  multipart?: boolean
  part_size?: number
  parts?: number
  expires_in?: number
}

export type RoanAttachmentView = {
  id: string
  task_id: string
  role?: string
  name?: string
  size?: number
  mime?: string
  sha256?: string
  status?: string
  url?: string
  download_url?: string
  storage_error?: string
  upload?: RoanAttachmentUpload
  [key: string]: unknown
}

type Credential = { baseUrl: string; key: string }

/** ATTACH-1：POST /v1/attachments 登记文件，返回附件、草稿 ID 与直传方式。 */
export async function createAttachment(
  cred: Credential,
  body: { name: string; size: number; sha256: string; mime: string; draft_id?: string }
): Promise<RoanResponse<RoanAttachmentView>> {
  return roanRequest<RoanAttachmentView>('POST', '/v1/attachments', { ...cred, body })
}

/** POST /v1/attachments/{id}/parts：为分片申请直传地址（每次最多 100 片）。 */
export async function attachmentPartUrls(
  cred: Credential,
  id: string,
  numbers: number[]
): Promise<RoanResponse<{ urls?: Record<string, string>; expires_in?: number }>> {
  return roanRequest('POST', `/v1/attachments/${encodeURIComponent(id)}/parts`, {
    ...cred,
    body: { numbers }
  })
}

/** POST /v1/attachments/{id}/complete：确认上传（分片需带 [{n, etag}]）。 */
export async function completeAttachment(
  cred: Credential,
  id: string,
  parts: { n: number; etag: string }[] | null
): Promise<RoanResponse<RoanAttachmentView>> {
  return roanRequest<RoanAttachmentView>(
    'POST',
    `/v1/attachments/${encodeURIComponent(id)}/complete`,
    { ...cred, body: { parts } }
  )
}

/** DELETE /v1/attachments/{id}：从未提交的草稿中撤回文件。 */
export async function deleteAttachment(
  cred: Credential,
  id: string
): Promise<RoanResponse<{ ok?: boolean }>> {
  return roanRequest('DELETE', `/v1/attachments/${encodeURIComponent(id)}`, cred)
}

/** GET /v1/tasks/{id}（带 10 分钟有效的附件下载地址）。 */
export async function getTaskWithKey(
  cred: Credential,
  taskId: string
): Promise<RoanResponse<RoanTaskDetail>> {
  return roanRequest<RoanTaskDetail>('GET', `/v1/tasks/${encodeURIComponent(taskId)}`, cred)
}

export async function listProjectsWithKey(
  cred: Credential
): Promise<RoanResponse<{ projects: RoanProjectOption[] }>> {
  return roanRequest<{ projects: RoanProjectOption[] }>('GET', '/v1/projects', cred)
}
