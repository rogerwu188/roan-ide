export { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
export { isTransferUrl } from '../../shared/roan/transfer-url'
import { translateMain } from '../i18n/main-translate'
import { outputRecords } from '../../shared/roan/task-outputs'
import { parseRoanTimestamp } from '../../shared/roan/utc-time'
import { isTransferUrl } from '../../shared/roan/transfer-url'
import { isAbsolute, join } from 'node:path'
import type { RoanChatOutputSaveInput, RoanChatResult } from '../../shared/roan/types'
import type { DownloadJob } from './roan-download-journal'
import type { DownloadSource } from './roan-range-download'
import { getTaskWithKey } from './roan-client'
import { ATTACHMENT_ID_RE } from './roan-chat-drafts'
import {
  TASK_ID_RE,
  type Credential,
  type Failure,
  fail,
  fromResponse,
  resolveIdentity,
  stillSameOwner,
  cleanProject,
  safeFileName
} from './roan-attachment-identity'
import {
  type SaveDialog,
  type Downloads,
  downloadChanged,
  downloadName,
  downloadTo
} from './roan-attachment-download'
export {
  scrubMessage,
  resolveIdentity,
  stillSameOwner,
  safeFileName
} from './roan-attachment-identity'
export { uploadChatAttachment, removeChatAttachment } from './roan-attachment-upload'
export { type SaveDialog } from './roan-attachment-download'
export { copyChatInput } from './roan-attachment-copy'

type OutputFound = { ok: true; view: ReturnType<typeof outputRecords>[number]; url: string }
type OutputLookup = OutputFound | Failure

export async function findOutput(
  cred: Credential,
  taskId: string,
  id: string,
  project: string
): Promise<OutputLookup> {
  const res = await getTaskWithKey(cred, taskId)
  if (!res.ok) {
    return res.status === 404
      ? fail(
          'TASK_NOT_FOUND',
          translateMain('roan.taskNotFoundOrAccessDenied', 'Task not found or access denied')
        )
      : fromResponse(res, translateMain('roan.couldntLoadTask', 'Couldn’t load task'))
  }
  const task = res.data
  if (!task || task.id !== taskId) {
    return fail(
      'TASK_NOT_FOUND',
      translateMain('roan.taskNotFoundOrAccessDenied', 'Task not found or access denied')
    )
  }
  if (typeof task.project !== 'string' || task.project.trim() !== project) {
    return fail(
      'PROJECT_MISMATCH',
      translateMain('roan.taskBelongsToAnotherProject', 'Task belongs to another project')
    )
  }
  const view = outputRecords(task).find((a) => a.id === id)
  if (!view) {
    return fail(
      'OUTPUT_NOT_FOUND',
      translateMain('roan.outputFileNotFoundForThisTask', 'Output file not found for this task')
    )
  }
  if (
    view.status !== 'ready' ||
    view.storage_error ||
    (view.expires_at && parseRoanTimestamp(view.expires_at) <= Date.now())
  ) {
    return fail(
      'OUTPUT_NOT_READY',
      translateMain('roan.outputFileNotReadyOrExpired', 'Output file not ready or expired')
    )
  }
  const url = view.download_url ?? view.url
  if (!isTransferUrl(url, cred.baseUrl)) {
    return fail(
      'DOWNLOAD_EXPIRED',
      translateMain(
        'roan.downloadLinkOrStorageUnavailableTryAgainLater',
        'Download link or storage unavailable. Try again later.'
      )
    )
  }
  return { ok: true, view, url }
}

type AuthorizedOutput = OutputFound & { cred: Credential; owner: string; project: string }

/** 核对账号、项目、任务归属和文件状态；下载与预览共用。 */
export async function authorizeOutput(
  input: RoanChatOutputSaveInput
): Promise<AuthorizedOutput | Failure> {
  if (
    !input ||
    typeof input.taskId !== 'string' ||
    !TASK_ID_RE.test(input.taskId) ||
    typeof input.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(input.id)
  ) {
    return fail(
      'OUTPUT_NOT_FOUND',
      translateMain('roan.outputFileNotFoundForThisTask', 'Output file not found for this task')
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
  const found = await findOutput(who.cred, input.taskId, input.id, project)
  return found.ok ? { ...found, cred: who.cred, owner: who.owner, project } : found
}

export function outputSource(
  first: AuthorizedOutput,
  input: RoanChatOutputSaveInput
): DownloadSource {
  const { cred, owner, project, view, url } = first
  return {
    url,
    size: view.size,
    sha256: view.sha256,
    refresh: async () => {
      if (!(await stillSameOwner(cred, owner))) {
        return
      }
      const next = await findOutput(cred, input.taskId, input.id, project)
      if (next.ok && next.view.size === view.size && next.view.sha256 === view.sha256) {
        return next.url
      }
      return undefined
    }
  }
}

export async function saveChatOutput(
  input: RoanChatOutputSaveInput,
  chooseTarget: SaveDialog | Downloads,
  job?: DownloadJob
): Promise<RoanChatResult> {
  const previous = job?.previous
  const first = await authorizeOutput(input)
  if (
    previous &&
    (first.ok
      ? first.view.sha256 !== previous.sha256 || first.view.size !== previous.size
      : ['OUTPUT_NOT_FOUND', 'OUTPUT_NOT_READY', 'TASK_NOT_FOUND', 'DOWNLOAD_EXPIRED'].includes(
          first.errorCode
        ))
  ) {
    await job.discard()
    return downloadChanged()
  }
  if (!first.ok) {
    return first
  }
  const { cred, owner } = first
  const name = safeFileName(first.view.name, 'output')
  const target =
    previous?.target ??
    (typeof chooseTarget === 'function'
      ? await chooseTarget(name)
      : join(chooseTarget.directory, downloadName(name)))
  if (!target) {
    return fail('CANCELLED', translateMain('roan.saveCanceled', 'Save canceled'))
  }
  if (typeof target !== 'string' || !isAbsolute(target)) {
    return fail(
      'SAVE_FAILED',
      translateMain(
        'roan.cantWriteHereChooseAnotherLocation',
        'Can’t write here. Choose another location.'
      )
    )
  }
  if (!(await stillSameOwner(cred, owner))) {
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  const out = await downloadTo(
    outputSource(first, input),
    target,
    () => stillSameOwner(cred, owner),
    job,
    name
  )
  if (out.ok) {
    if (typeof chooseTarget !== 'function') {
      chooseTarget.saved(out.path)
    }
    return { ok: true }
  }
  return (
    out.failure ??
    fail(
      'DOWNLOAD_EXPIRED',
      translateMain(
        'roan.linkExpiredOrConnectionLostTryAgainLater',
        'Link expired or connection lost. Try again later.'
      )
    )
  )
}
