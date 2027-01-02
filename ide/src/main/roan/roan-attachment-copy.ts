import {
  initialInputCount,
  inputAvailability,
  restoreFailure,
  sourceAttachmentIds,
  turnInputs
} from '../../shared/roan/restore-turn'
import { reviewOwner } from './roan-review-comments'
import { isTransferUrl } from '../../shared/roan/transfer-url'
import { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
import { downloadBytes } from './roan-range-download'
import type { RoanChatInputCopy, RoanChatAttachmentUploadResult } from '../../shared/roan/types'
import { getTaskWithKey, getMeWithKey, listProjectsWithKey } from './roan-client'
import { ATTACHMENT_ID_RE, DRAFT_ID_RE, checkDraftForUpload } from './roan-chat-drafts'
import {
  TASK_ID_RE,
  resolveIdentity,
  stillSameOwner,
  cleanProject
} from './roan-attachment-identity'
import { uploadChatAttachment } from './roan-attachment-upload'

// Trust only a fresh task response under the same credential. Never take a URL from IPC.
export async function copyChatInput(
  input: RoanChatInputCopy
): Promise<RoanChatAttachmentUploadResult> {
  const unavailable = { ok: false, errorCode: 'INPUT_UNAVAILABLE' }
  if (
    !input ||
    typeof input.taskId !== 'string' ||
    !TASK_ID_RE.test(input.taskId) ||
    typeof input.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(input.id) ||
    !cleanProject(input.project) ||
    (input.draftId !== undefined &&
      (typeof input.draftId !== 'string' || !DRAFT_ID_RE.test(input.draftId))) ||
    input.taskId === input.draftId
  ) {
    return unavailable
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const { cred, owner } = who
  if (input.draftId) {
    const checked = checkDraftForUpload(input.draftId, {
      baseUrl: cred.baseUrl,
      owner,
      project: input.project
    })
    if (!checked.ok) {
      return checked
    }
  }
  const [me, projects, response] = await Promise.all([
    getMeWithKey(cred.key, cred.baseUrl),
    listProjectsWithKey(cred),
    getTaskWithKey(cred, input.taskId)
  ])
  if (!me.ok || reviewOwner(cred.baseUrl, me.data?.email) !== owner) {
    return unavailable
  }
  if (
    !projects.ok ||
    !Array.isArray(projects.data?.projects) ||
    projects.data.projects.filter((p) => (p?.project || p?.key || p?.name) === input.project)
      .length !== 1
  ) {
    return unavailable
  }
  const task = response.data
  if (!response.ok || !task || task.id !== input.taskId || !restoreFailure(task, input.project)) {
    return unavailable
  }
  const inputs = turnInputs(task)
  const count = initialInputCount(task)
  if (count === null || inputs.length > count) {
    return unavailable
  }
  const matches = inputs.filter((file) => file.id === input.id)
  const file = matches[0]
  if (matches.length !== 1 || inputAvailability(file, cred.baseUrl) !== 'available') {
    return unavailable
  }
  const url = file.download_url || file.url
  if (!isTransferUrl(url, cred.baseUrl) || !(await stillSameOwner(cred, owner))) {
    return unavailable
  }

  try {
    const bytes = await downloadBytes(
      {
        url,
        size: file.size ?? undefined,
        sha256: file.sha256 ?? undefined,
        refresh: async () => {
          if (!(await stillSameOwner(cred, owner))) {
            return
          }
          const next = await getTaskWithKey(cred, input.taskId)
          const fresh = next.data
          if (!next.ok || !fresh || fresh.id !== task.id || !restoreFailure(fresh, input.project)) {
            return
          }
          const inputs = turnInputs(fresh)
          const matches = inputs.filter((item) => item.id === file.id)
          const current = matches[0]
          if (
            inputs.length > (initialInputCount(fresh) ?? -1) ||
            matches.length !== 1 ||
            current.sha256 !== file.sha256 ||
            current.size !== file.size ||
            inputAvailability(current, cred.baseUrl) !== 'available'
          ) {
            return
          }
          return current.download_url || current.url || undefined
        }
      },
      MAX_CHAT_ATTACHMENT_BYTES
    )
    if (!(await stillSameOwner(cred, owner))) {
      return unavailable
    }

    return await uploadChatAttachment(
      {
        expectedOwner: owner,
        project: input.project,
        draftId: input.draftId,
        name: file.name!,
        mime: file.mime ?? 'application/octet-stream',
        bytes
      },
      { taskId: task.id, ids: sourceAttachmentIds(task) }
    )
  } catch {
    return unavailable
  }
}
