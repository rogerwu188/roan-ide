import { satisfies } from 'semver'
import { translateMain } from '../i18n/main-translate'
import type {
  RoanCreateProjectOptions,
  RoanEventsResponse,
  RoanProjectOption,
  RoanReceiptEvent,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEvent,
  RoanTaskListOptions,
  RoanTaskListResponse,
  RoanWorker,
  RoanWorkersResponse
} from '../../shared/roan/types'
import { loadRoanKey } from './roan-keychain'
import { roanBaseUrl, roanRequest, currentReviewOwner, type RoanResponse } from './roan-http'
export * from './roan-http'
import { taskRepositoryFields } from '../../shared/roan/task-repository'
import { taskModelBody, type RoanModelsResponse } from '../../shared/roan/task-model'
import {
  ATTACHMENT_ID_RE,
  MAX_DRAFT_FILES,
  checkAttachmentsForSubmit,
  markDraftSubmitted
} from './roan-chat-drafts'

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
    return {
      ok: false,
      errorCode: 'ROAN_NOT_LOGGED_IN',
      errorMsg: translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    }
  }
  if (input.expectedOwner !== undefined) {
    const owner = input.expectedOwner && (await currentReviewOwner(baseUrl, keyInfo))
    if (!owner) {
      return {
        ok: false,
        errorCode: 'ROAN_ACCOUNT_UNVERIFIED',
        errorMsg: translateMain(
          'roan.cantVerifyTheCurrentAccountRightNow',
          'Can’t verify the current account right now'
        )
      }
    }
    if (owner !== input.expectedOwner) {
      return {
        ok: false,
        errorCode: 'ROAN_ACCOUNT_CHANGED',
        errorMsg: translateMain(
          'roan.accountChangedReopenTheTask',
          'Account changed. Reopen the task.'
        )
      }
    }
  }
  if (!input.prompt?.trim()) {
    return {
      ok: false,
      errorCode: 'EMPTY_PROMPT',
      errorMsg: translateMain('roan.enterATaskDescription', 'Enter a task description')
    }
  }
  let attachmentIds: string[] = []
  let attachmentDraft: string | undefined
  if (input.attachments !== undefined) {
    if (
      !Array.isArray(input.attachments) ||
      input.attachments.length > MAX_DRAFT_FILES ||
      input.attachments.some((id) => typeof id !== 'string' || !ATTACHMENT_ID_RE.test(id))
    ) {
      return {
        ok: false,
        errorCode: 'BAD_ATTACHMENTS',
        errorMsg: translateMain(
          'roan.invalidAttachmentListAddTheAttachmentsAgain',
          'Invalid attachment list. Add the attachments again.'
        )
      }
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
        errorCode: 'ROAN_ACCOUNT_UNVERIFIED',
        errorMsg: translateMain(
          'roan.cantVerifyTheCurrentAccountRightNow',
          'Can’t verify the current account right now'
        )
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
      errorMsg: translateMain(
        'roan.enterAGitHubOwnerNameOrAClone',
        'Enter a GitHub owner/name or a clone URL without credentials'
      )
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
    if (input.appendIfActive === true) {
      body.append_if_active = true
    }
  } else if (body.project && typeof input.allowDispatchTools === 'boolean') {
    body.allow_dispatch_tools = input.allowDispatchTools
  }
  if (input.idempotencyKey?.trim()) {
    body.idempotency_key = input.idempotencyKey.trim()
  }
  if (attachmentIds.length) {
    body.attachments = attachmentIds
  }
  Object.assign(body, taskModelBody(input))

  type Submission = RoanTaskDetail & Pick<RoanSubmitResult, 'created' | 'appended' | 'addition'>
  const res = await roanRequest<Submission>('POST', '/v1/tasks', {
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
  const data = res.data
  if (!data?.id) {
    return {
      ok: false,
      errorCode: 'INVALID_TASK',
      errorMsg: translateMain(
        'roan.deliveryNotConfirmedTryAgain',
        'Delivery not confirmed. Try again.'
      )
    }
  }
  if (attachmentDraft) {
    markDraftSubmitted(attachmentDraft)
  }
  const { appended, addition, ...task } = data
  return {
    ok: true,
    task,
    created: appended !== true && data.created !== false,
    appended: appended === true,
    ...(appended === true ? { addition } : {})
  }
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
  limit = 200
): Promise<RoanResponse<{ events: RoanTaskEvent[]; status?: string }>> {
  return roanRequest<{ events: RoanTaskEvent[]; status?: string }>(
    'GET',
    `/v1/tasks/${encodeURIComponent(taskId)}/events/recent`,
    { query: { limit } }
  )
}

/** 可选模型：GET /v1/models（旧调度中心没有此接口，调用方按失败处理即可）。 */
export async function listModels(): Promise<RoanResponse<RoanModelsResponse>> {
  return roanRequest<RoanModelsResponse>('GET', '/v1/models')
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

/** 调度中心签发的上传方式：一次 PUT，或分片（每片再申请地址）。 */
export * from './roan-attachment-client'
