import { overviewCounts, type PoolOverview, type SlotCounts } from '../../shared/roan/pool-summary'
import { serviceSite, siteCredential } from './roan-service-site'
import { satisfies } from 'semver'
import type {
  RoanCreateProjectOptions,
  RoanEventsResponse,
  RoanProjectOption,
  RoanReceiptEvent,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent,
  RoanTaskListOptions,
  RoanTaskListResponse,
  RoanWorker,
  RoanWorkersResponse
} from '../../shared/roan/types'
import { currentReviewOwner, roanRequest, type RoanResponse } from './roan-http'
import type { RoanModelsResponse } from '../../shared/roan/task-model'
import type { PoolAccount } from './roan-submit-task'
export { submitTask } from './roan-submit-task'
export * from './roan-http'

/** 调度中心签发的上传方式：一次 PUT，或分片（每片再申请地址）。 */
export * from './roan-attachment-client'

export async function listProjects(): Promise<RoanResponse<{ projects: RoanProjectOption[] }>> {
  return roanRequest<{ projects: RoanProjectOption[] }>('GET', '/v1/projects')
}

export async function supportsDispatchTools(): Promise<boolean> {
  const res = await roanRequest<{ version?: string }>('GET', '/v1/version', {
    key: null,
    timeoutMs: 2_000
  })
  const version = res.data?.version
  return res.ok && typeof version === 'string' && satisfies(version, '>=0.5.100')
}

/**
 * 本地代码能力：GET /v1/me/workspace（docs/ide-workspace.md）。旧站点没有此接口，返回 404。
 * available 为 false 时仍可提交，任务会排队，所以不据此拦截。
 */
export async function workspaceSupport(
  cred: { baseUrl: string; key: string },
  project?: string
): Promise<RoanResponse<{ version?: number; max_bytes?: number }>> {
  return roanRequest('GET', '/v1/me/workspace', { ...cred, query: { project } })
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

export async function listTasks(
  options: RoanTaskListOptions = {}
): Promise<RoanResponse<RoanTaskListResponse>> {
  return roanRequest<RoanTaskListResponse>('GET', '/v1/tasks', {
    query: {
      limit: options.limit ?? 50,
      status: options.status,
      project: options.project,
      submitter: options.submitter
    }
  })
}

export function getTask(taskId: string, account?: PoolAccount) {
  return roanRequest<RoanTaskDetail>('GET', `/v1/tasks/${encodeURIComponent(taskId)}`, account)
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
  limit = 200
): Promise<RoanResponse<{ events: RoanTaskEvent[]; status?: string }>> {
  return roanRequest<{ events: RoanTaskEvent[]; status?: string }>(
    'GET',
    `/v1/tasks/${encodeURIComponent(taskId)}/events/recent`,
    { query: { limit } }
  )
}

/** 可选模型：GET /v1/models（旧调度中心没有此接口，调用方按失败处理即可）。 */
export async function listModels(account?: PoolAccount): Promise<RoanResponse<RoanModelsResponse>> {
  return roanRequest<RoanModelsResponse>('GET', '/v1/models', account)
}

/** 算力池只读视图：GET /v1/workers。 */
export async function listWorkers(): Promise<RoanResponse<RoanWorkersResponse>> {
  return roanRequest<RoanWorkersResponse>('GET', '/v1/workers')
}

export async function readPool() {
  const { baseUrl } = serviceSite()
  const login = await siteCredential(baseUrl, 'pool')
  if (!login) {
    throw new Error('ROAN_NOT_LOGGED_IN')
  }
  const { key, source, owner } = login
  if (owner && source === 'env' && (await currentReviewOwner(baseUrl, { key, source })) !== owner) {
    throw new Error('ROAN_ACCOUNT_CHANGED')
  }
  const options = { baseUrl, key }
  login.assertCurrent()
  const [workers, overview] = await Promise.all([
    roanRequest<RoanWorkersResponse>('GET', '/v1/workers', options),
    roanRequest<PoolOverview>('GET', '/v1/pool/summary', { ...options, timeoutMs: 5000 })
  ])
  login.assertCurrent()
  const summary = overview.ok ? overview.data : undefined
  let counts = overviewCounts(summary)
  if (!counts && workers.ok) {
    // Earlier versions of the web overview read the shared pool directly from /v1/slots.
    const slots = await roanRequest<SlotCounts>('GET', '/v1/slots', { ...options, timeoutMs: 5000 })
    login.assertCurrent()
    if (slots.ok) {
      counts = overviewCounts(slots.data)
    }
  }
  if (!workers.ok && !summary) {
    return { ok: false, errorCode: workers.errorCode, errorMsg: workers.errorMsg }
  }
  return {
    ok: true,
    workers: workers.data?.workers ?? [],
    server: workers.data?.server,
    summary: {
      slots: counts && { total: counts.total, available: counts.idle },
      api_channels: Array.isArray(summary?.api_channels) ? summary.api_channels : undefined,
      terminals: Array.isArray(summary?.terminals) ? summary.terminals : undefined
    }
  }
}

export function cancelTask(taskId: string, account?: PoolAccount) {
  return roanRequest<RoanTask>('POST', `/v1/tasks/${encodeURIComponent(taskId)}/cancel`, {
    ...account,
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

/** example-change 网页授权：一次性授权码换个人密钥（不需要登录；授权码即凭据）。 */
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
