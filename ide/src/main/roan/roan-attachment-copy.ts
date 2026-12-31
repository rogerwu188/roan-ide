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
import { createHash } from 'node:crypto'
import type { RoanChatInputCopy, RoanChatAttachmentUploadResult } from '../../shared/roan/types'
import { getTaskWithKey, getMeWithKey, listProjectsWithKey } from './roan-client'
import { ATTACHMENT_ID_RE, DRAFT_ID_RE, checkDraftForUpload } from './roan-chat-drafts'
import {
  TRANSFER_TIMEOUT_MS,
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
  const me = await getMeWithKey(cred.key, cred.baseUrl)
  if (!me.ok || reviewOwner(cred.baseUrl, me.data?.email) !== owner) {
    return unavailable
  }
  const projects = await listProjectsWithKey(cred)
  if (
    !projects.ok ||
    !Array.isArray(projects.data?.projects) ||
    projects.data.projects.filter((p) => (p?.project || p?.key || p?.name) === input.project)
      .length !== 1
  ) {
    return unavailable
  }
  const response = await getTaskWithKey(cred, input.taskId)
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
    const res = await fetch(url, {
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(TRANSFER_TIMEOUT_MS)
    })
    if (res.status !== 200 || !res.body) {
      await res.body?.cancel()
      return unavailable
    }
    const reader = res.body.getReader()
    const chunks: Uint8Array[] = []
    let size = 0
    for (;;) {
      const { done, value } = await reader.read()
      if (done) {
        break
      }
      size += value.byteLength
      if (size > (file.size ?? MAX_CHAT_ATTACHMENT_BYTES)) {
        await reader.cancel()
        return unavailable
      }
      chunks.push(value)
    }
    const bytes = Buffer.concat(chunks, size)
    if (
      (file.size != null && size !== file.size) ||
      (file.sha256 != null &&
        createHash('sha256').update(bytes).digest('hex') !== file.sha256.toLowerCase()) ||
      !(await stillSameOwner(cred, owner))
    ) {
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
