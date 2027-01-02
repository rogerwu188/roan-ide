import { transferConfirmed, transferProgress } from './roan-transfer-progress'
import { translateMain } from '../i18n/main-translate'
import { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
import { createHash } from 'node:crypto'
import type {
  RoanChatAttachmentRemoveInput,
  RoanChatAttachmentUploadInput,
  RoanChatAttachmentUploadResult,
  RoanChatResult
} from '../../shared/roan/types'
import {
  completeAttachment,
  createAttachment,
  deleteAttachment,
  listProjectsWithKey
} from './roan-client'
import {
  ATTACHMENT_ID_RE,
  DRAFT_ID_RE,
  checkAttachmentForRemove,
  checkDraftForUpload,
  forgetAttachment,
  rememberAttachment
} from './roan-chat-drafts'
import {
  MIME_RE,
  type Failure,
  fail,
  fromResponse,
  resolveIdentity,
  stillSameOwner,
  cleanProject,
  projectListed,
  safeFileName
} from './roan-attachment-identity'
import { transferSingle, transferParts } from './roan-attachment-transfer'

function validUploadInput(input: RoanChatAttachmentUploadInput): Failure | null {
  if (!input || typeof input !== 'object') {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentDetails', 'Invalid attachment details')
    )
  }
  if (!(input.bytes instanceof Uint8Array)) {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentContent', 'Invalid attachment content')
    )
  }
  if (input.bytes.byteLength > MAX_CHAT_ATTACHMENT_BYTES) {
    return fail(
      'TOO_LARGE',
      translateMain(
        'roan.maximumAttachmentSizeIsMiB',
        'Maximum attachment size is {{value0}} MiB',
        { value0: Math.floor(MAX_CHAT_ATTACHMENT_BYTES / 1024 / 1024) }
      )
    )
  }
  if (typeof input.name !== 'string' || !input.name.trim() || input.name.length > 1024) {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentName', 'Invalid attachment name')
    )
  }
  if (input.mime !== undefined && typeof input.mime !== 'string') {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentType', 'Invalid attachment type')
    )
  }
  if (
    input.draftId !== undefined &&
    (typeof input.draftId !== 'string' || !DRAFT_ID_RE.test(input.draftId))
  ) {
    return fail(
      'BAD_DRAFT',
      translateMain(
        'roan.draftMissingOrExpiredAddTheAttachmentsAgain',
        'Draft missing or expired. Add the attachments again.'
      )
    )
  }
  return null
}

export async function uploadChatAttachment(
  input: RoanChatAttachmentUploadInput,
  source?: { taskId: string; ids: string[] }
): Promise<RoanChatAttachmentUploadResult> {
  const invalid = validUploadInput(input)
  if (invalid) {
    return invalid
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail(
      'PROJECT_REQUIRED',
      translateMain('roan.selectAProjectFirst', 'Select a project first')
    )
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const { cred, owner } = who
  const scope = { baseUrl: cred.baseUrl, owner, project }
  if (input.draftId) {
    const checked = checkDraftForUpload(input.draftId, scope)
    if (!checked.ok) {
      return checked
    }
  } else {
    // 新草稿：项目必须是当前账号可见的项目；读取失败不当成“有权限”。
    const listed = await listProjectsWithKey(cred)
    if (!listed.ok) {
      return fromResponse(
        listed,
        translateMain('roan.couldntLoadProjects', 'Couldn’t load projects')
      )
    }
    if (!projectListed(listed.data?.projects ?? [], project)) {
      return fail(
        'PROJECT_NOT_FOUND',
        translateMain(
          'roan.projectUnavailableForThisAccountSelectAnother',
          'Project unavailable for this account. Select another.'
        )
      )
    }
  }
  const bytes = input.bytes
  const mime =
    typeof input.mime === 'string' && MIME_RE.test(input.mime.trim()) ? input.mime.trim() : ''
  const created = await createAttachment(cred, {
    name: safeFileName(input.name),
    size: bytes.byteLength,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    mime: mime || 'application/octet-stream',
    ...(input.draftId ? { draft_id: input.draftId } : {})
  })
  if (!created.ok) {
    return fromResponse(
      created,
      translateMain('roan.couldntRequestAnUpload', 'Couldn’t request an upload')
    )
  }
  const view = created.data
  if (
    !view ||
    typeof view.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(view.id) ||
    typeof view.task_id !== 'string' ||
    !DRAFT_ID_RE.test(view.task_id) ||
    source?.ids.includes(view.id) ||
    view.task_id === source?.taskId ||
    (input.draftId && view.task_id !== input.draftId)
  ) {
    return fail(
      'BAD_UPLOAD_GRANT',
      translateMain(
        'roan.roanOSReturnedInvalidAttachmentDetails',
        'ROAN OS returned invalid attachment details'
      )
    )
  }
  const abandon = async (failure: Failure): Promise<Failure> => {
    // 未完成的上传立即撤回（同一账号同一密钥）；失败也无妨，调度中心会定期清理。
    await deleteAttachment(cred, view.id).catch(() => undefined)
    return failure
  }
  const progress = transferProgress(true)
  let parts: { n: number; etag: string }[] | null = null
  if (view.upload?.multipart) {
    const out = await transferParts(cred, view, bytes, progress)
    if ('ok' in out) {
      return abandon(out)
    }
    parts = out.parts
  } else {
    const failure = await transferSingle(view, bytes.slice(), cred.baseUrl, progress)
    if (failure) {
      return abandon(failure)
    }
  }
  const done = await completeAttachment(cred, view.id, parts)
  if (!done.ok) {
    return abandon(
      fromResponse(done, translateMain('roan.couldntConfirmUpload', 'Couldn’t confirm upload'))
    )
  }
  if (!(await stillSameOwner(cred, owner))) {
    // 上传途中换了账号：不登记给新账号使用，草稿由调度中心按期清理。
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  rememberAttachment(view.id, view.task_id, scope)
  transferConfirmed()
  return { ok: true, id: view.id, draftId: view.task_id }
}

export async function removeChatAttachment(
  input: RoanChatAttachmentRemoveInput
): Promise<RoanChatResult> {
  if (!input || typeof input.id !== 'string' || !ATTACHMENT_ID_RE.test(input.id)) {
    return fail(
      'UNKNOWN_ATTACHMENT',
      translateMain('roan.attachmentMissingOrRemoved', 'Attachment missing or removed')
    )
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail(
      'PROJECT_REQUIRED',
      translateMain('roan.selectAProjectFirst', 'Select a project first')
    )
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const checked = checkAttachmentForRemove(input.id, {
    baseUrl: who.cred.baseUrl,
    owner: who.owner,
    project
  })
  if (!checked.ok) {
    return checked
  }
  const res = await deleteAttachment(who.cred, input.id)
  if (!res.ok && !(res.status === 404 || res.errorCode === 'NOT_FOUND')) {
    return fromResponse(
      res,
      translateMain('roan.couldntRemoveAttachment', 'Couldn’t remove attachment')
    )
  }
  forgetAttachment(input.id, who.owner)
  return { ok: true }
}
