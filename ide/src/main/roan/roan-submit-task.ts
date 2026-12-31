import { translateMain } from '../i18n/main-translate'
import type { RoanSubmitInput, RoanSubmitResult, RoanTaskDetail } from '../../shared/roan/types'
import { loadRoanKey } from './roan-keychain'
import { roanBaseUrl, roanRequest, currentReviewOwner } from './roan-http'
import { taskRepositoryFields } from '../../shared/roan/task-repository'
import { taskModelBody } from '../../shared/roan/task-model'
import {
  ATTACHMENT_ID_RE,
  MAX_DRAFT_FILES,
  checkAttachmentsForSubmit,
  markDraftSubmitted
} from './roan-chat-drafts'

export type PoolAccount = Awaited<ReturnType<typeof loadRoanKey>> & { baseUrl: string; key: string }

/** 派单：写死调用 POST /v1/tasks，不经过本机 AI。 */
export async function submitTask(
  input: RoanSubmitInput,
  generation?: { account: PoolAccount; adapter: 'claude_code' | 'codex'; timeoutSeconds: number }
): Promise<RoanSubmitResult> {
  const baseUrl = generation?.account.baseUrl ?? roanBaseUrl()
  const keyInfo = generation?.account ?? (await loadRoanKey(baseUrl))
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
  let attachmentDraft: { id: string; owner: string } | undefined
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
  const uploadedIds = input.workspace
    ? [...attachmentIds, input.workspace.attachment_id]
    : attachmentIds
  if (uploadedIds.length) {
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
    const checked = checkAttachmentsForSubmit(uploadedIds, {
      baseUrl,
      owner,
      project: input.project?.trim() ?? ''
    })
    if (!checked.ok) {
      return { ok: false, errorCode: checked.errorCode, errorMsg: checked.errorMsg }
    }
    if (checked.draftId) {
      attachmentDraft = { id: checked.draftId, owner }
    }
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
  if (input.workspace) {
    const { attachment_id, head, branch, repo } = input.workspace
    body.workspace = { attachment_id, head, branch, repo }
  }
  if (input.adapter && !body.continue_from) {
    body.adapter = input.adapter
  }
  Object.assign(body, taskModelBody(input))
  if (generation) {
    body.adapter = generation.adapter
    body.resource_class = 'light'
    body.timeout_s = generation.timeoutSeconds
    body.allow_dispatch_tools = false
  }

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
    markDraftSubmitted(attachmentDraft.id, attachmentDraft.owner)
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
