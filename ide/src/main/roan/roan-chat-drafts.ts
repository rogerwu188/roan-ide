import { translateMain } from '../i18n/main-translate'
/**
 * 对话附件草稿登记（仅主进程内存）。
 *
 * 调度中心的草稿（draft_id = 未提交任务 ID）本身不带项目，这里把本机上传的每个附件绑定到
 * 调度中心地址、账号（reviewOwner 摘要）、项目和草稿，提交、移除、追加前都按此校验，
 * 防止换账号、切项目或渲染层误传其他附件 ID。不落盘、不记录链接或密钥。
 */

import { MAX_DRAFT_FILES } from '../../shared/roan/chat-limits'
export const ATTACHMENT_ID_RE = /^a_[0-9a-f]{16}$/
export const DRAFT_ID_RE = /^t_[0-9a-f]{16}$/
export { MAX_DRAFT_FILES }
const MAX_ENTRIES = 500

export type ChatDraftScope = {
  baseUrl: string
  owner: string
  project: string
}

type Entry = ChatDraftScope & {
  id: string
  draftId: string
  submitted: boolean
}

const entries = new Map<string, Entry>()

function attachmentKey(owner: string, id: string): string {
  return JSON.stringify([owner, id])
}

// Preserve the scope error for an attachment that exists only under another account.
function findEntry(id: string, owner: string): Entry | undefined {
  return (
    entries.get(attachmentKey(owner, id)) ?? [...entries.values()].find((entry) => entry.id === id)
  )
}

function sameScope(entry: ChatDraftScope, scope: ChatDraftScope): boolean {
  return (
    entry.baseUrl === scope.baseUrl &&
    entry.owner === scope.owner &&
    entry.project === scope.project
  )
}

export type DraftCheck = { ok: true } | { ok: false; errorCode: string; errorMsg: string }

/** 追加文件前：草稿必须是本机、本账号、本项目上传过且尚未提交的草稿。 */
export function checkDraftForUpload(draftId: string, scope: ChatDraftScope): DraftCheck {
  const matching = [...entries.values()].filter((e) => e.draftId === draftId)
  const own = matching.filter((e) => e.owner === scope.owner)
  const rows = own.length ? own : matching
  if (!rows.length) {
    return {
      ok: false,
      errorCode: 'BAD_DRAFT',
      errorMsg: translateMain(
        'roan.draftMissingOrExpiredAddTheAttachmentsAgain',
        'Draft missing or expired. Add the attachments again.'
      )
    }
  }
  if (rows.some((e) => !sameScope(e, scope))) {
    return {
      ok: false,
      errorCode: 'DRAFT_SCOPE_MISMATCH',
      errorMsg: translateMain(
        'roan.attachmentDraftBelongsToAnotherAccountOrProject',
        'Attachment draft belongs to another account or project'
      )
    }
  }
  if (rows.some((e) => e.submitted)) {
    return {
      ok: false,
      errorCode: 'ALREADY_SUBMITTED',
      errorMsg: translateMain(
        'roan.draftAlreadySentAttachFilesToANew',
        'Draft already sent. Attach files to a new message.'
      )
    }
  }
  if (rows.length >= MAX_DRAFT_FILES) {
    return {
      ok: false,
      errorCode: 'TOO_MANY_FILES',
      errorMsg: translateMain(
        'roan.upToAttachmentsAtATime',
        'Up to {{value0}} attachments at a time',
        { value0: MAX_DRAFT_FILES }
      )
    }
  }
  return { ok: true }
}

export function rememberAttachment(id: string, draftId: string, scope: ChatDraftScope): void {
  const key = attachmentKey(scope.owner, id)
  entries.delete(key)
  entries.set(key, { ...scope, id, draftId, submitted: false })
  while (entries.size > MAX_ENTRIES) {
    const oldest = entries.keys().next().value
    if (oldest === undefined) {
      break
    }
    entries.delete(oldest)
  }
}

/** 移除前：附件必须属于当前账号与项目。返回其草稿 ID。 */
export function checkAttachmentForRemove(
  id: string,
  scope: ChatDraftScope
): DraftCheck & { draftId?: string } {
  const entry = findEntry(id, scope.owner)
  if (!entry) {
    return {
      ok: false,
      errorCode: 'UNKNOWN_ATTACHMENT',
      errorMsg: translateMain('roan.attachmentMissingOrRemoved', 'Attachment missing or removed')
    }
  }
  if (!sameScope(entry, scope)) {
    return {
      ok: false,
      errorCode: 'DRAFT_SCOPE_MISMATCH',
      errorMsg: translateMain(
        'roan.attachmentBelongsToAnotherAccountOrProject',
        'Attachment belongs to another account or project'
      )
    }
  }
  if (entry.submitted) {
    return {
      ok: false,
      errorCode: 'ALREADY_SUBMITTED',
      errorMsg: translateMain(
        'roan.attachmentSentWithTheTaskItCantBe',
        'Attachment sent with the task. It can’t be removed.'
      )
    }
  }
  return { ok: true, draftId: entry.draftId }
}

export function forgetAttachment(id: string, owner: string): void {
  entries.delete(attachmentKey(owner, id))
}

/**
 * 提交前：所有附件 ID 必须是当前账号、当前项目、同一草稿登记过的。
 * 已提交过的草稿仍允许（同一幂等键重试由调度中心判定）。
 */
export function checkAttachmentsForSubmit(
  ids: string[],
  scope: ChatDraftScope
): DraftCheck & { draftId?: string } {
  let draftId: string | undefined
  for (const id of ids) {
    const entry = findEntry(id, scope.owner)
    if (!entry) {
      return {
        ok: false,
        errorCode: 'UNKNOWN_ATTACHMENT',
        errorMsg: translateMain(
          'roan.attachmentMissingOrRemovedUploadItAgain',
          'Attachment missing or removed. Upload it again.'
        )
      }
    }
    if (!sameScope(entry, scope)) {
      return {
        ok: false,
        errorCode: 'DRAFT_SCOPE_MISMATCH',
        errorMsg: translateMain(
          'roan.attachmentBelongsToAnotherAccountOrProject',
          'Attachment belongs to another account or project'
        )
      }
    }
    if (draftId !== undefined && entry.draftId !== draftId) {
      return {
        ok: false,
        errorCode: 'BAD_DRAFT',
        errorMsg: translateMain(
          'roan.allAttachmentsMustComeFromTheSameDraft',
          'All attachments must come from the same draft'
        )
      }
    }
    draftId = entry.draftId
  }
  return { ok: true, draftId }
}

export function markDraftSubmitted(draftId: string, owner: string): void {
  for (const entry of entries.values()) {
    if (entry.owner === owner && entry.draftId === draftId) {
      entry.submitted = true
    }
  }
}

/** 登出时仅删除该成员的草稿，切换时保留其他成员的上传记录。 */
export function clearChatDrafts(owner?: string): void {
  if (!owner) {
    entries.clear()
    return
  }
  for (const [key, entry] of entries) {
    if (entry.owner === owner) {
      entries.delete(key)
    }
  }
}
