import { translate } from '@/i18n/i18n'
import type { ChatApi } from './project-chat'
import type { DraftSession } from './project-chat-session'
import type { DraftItem as Item, Recovery } from './project-chat-recovery'
import { MAX_CHAT_ATTACHMENT_BYTES, MAX_DRAFT_FILES } from '../../../../shared/roan/chat-limits'
export function attachmentError(count: number, size: number): string {
  if (count > MAX_DRAFT_FILES) {
    return translate('roan.upToAttachmentsPerDraft', 'Up to {{value0}} attachments per draft.', {
      value0: MAX_DRAFT_FILES
    })
  }
  if (!Number.isSafeInteger(size) || size < 0 || size > MAX_CHAT_ATTACHMENT_BYTES) {
    return translate(
      'roan.invalidSizeEachAttachmentMustBeMiBOr',
      'Invalid size. Each attachment must be {{value0}} MiB or less.',
      { value0: MAX_CHAT_ATTACHMENT_BYTES / 1024 / 1024 }
    )
  }
  return ''
}

// The main process already scrubs messages; never show a link even if one slips through.
function uploadReason(message: string | undefined): string {
  return (message ?? '')
    .replace(/[a-z][a-z0-9+.-]*:\/\/\S+/gi, '')
    .trim()
    .slice(0, 300)
}

export async function upload(
  session: DraftSession,
  api: ChatApi,
  files: File[],
  current: () => boolean,
  replace?: Item
): Promise<void> {
  if (session.state.busy || !current()) {
    return
  }
  if (
    replace &&
    (!replace.issue ||
      !session.state.items.includes(replace) ||
      !files.length ||
      (replace.issue !== 'unknown' && files.length !== 1))
  ) {
    return
  }
  // Validate the whole selection before retrying pending files or touching the draft.
  const count = session.state.items.length + files.length - (replace ? 1 : 0)
  const issue =
    attachmentError(count, 0) ||
    [...session.state.items.flatMap((item) => (item.file ? [item.file] : [])), ...files]
      .map((file) => attachmentError(count, file.size))
      .find(Boolean)
  if (issue) {
    session.update({
      error:
        issue +
        translate(
          'roan.batchNotUploadedSelectFilesAgainDraftSaved',
          'Batch not uploaded. Select files again. Draft saved.'
        )
    })
    return
  }
  const additions = files.map((file) => ({ file, name: file.name }))
  const items: Item[] = replace
    ? session.state.items.flatMap<Item>((item) => (item === replace ? additions : [item]))
    : [...session.state.items, ...additions]
  const { recovery } = session.state
  session.update({ busy: translate('roan.uploading', 'Uploading…'), items: [...items], error: '' })
  // New files go first, so earlier failures can't hold them up. Display order is unchanged.
  const isNew = (index: number): boolean => additions.some((item) => item === items[index])
  const indexes = [...items.keys()]
  const order = [...indexes.filter(isNew), ...indexes.filter((index) => !isNew(index))]
  const failed: string[] = []
  const incomplete = translate(
    'roan.uploadIncompleteRetryOrRemoveThePendingFiles',
    'Upload incomplete. Retry or remove the pending files.'
  )
  try {
    if (recovery && !(await session.checkRecovery(api, recovery, current, 'upload'))) {
      return
    }
    const pending = order.filter((index) => !items[index].id && !items[index].issue)
    while (pending.length) {
      // Wait for a shared draft ID. Keep large file buffers out of concurrent IPC calls.
      const batch = [pending.shift()!]
      while (
        session.draftId &&
        pending.length &&
        batch.length < 4 &&
        [...batch, pending[0]].every(
          (index) => (items[index].file?.size ?? Infinity) <= 8 * 1024 * 1024
        )
      ) {
        batch.push(pending.shift()!)
      }
      const results = await Promise.allSettled(
        batch.map((index) => uploadOne(session, api, items, index, recovery, current))
      )
      for (const [i, result] of results.entries()) {
        if (result.status === 'rejected') {
          throw result.reason
        }
        const reason = result.value
        const item = items[batch[i]]
        if (reason !== null) {
          failed.push(reason ? `${item.name}: ${reason}` : item.name)
        }
      }
    }
    if (failed.length) {
      session.update({ error: [incomplete, ...failed].join('\n') })
    }
  } catch {
    session.update({ error: [incomplete, ...failed].join('\n') })
  } finally {
    session.update({ busy: '' })
  }
}

// Null when nothing is left to retry, otherwise why. Throws only when the whole batch must stop.
async function uploadOne(
  session: DraftSession,
  api: ChatApi,
  items: Item[],
  index: number,
  recovery: Recovery | undefined,
  current: () => boolean
): Promise<string | null> {
  if (!current()) {
    throw new Error('Draft changed before upload')
  }
  const item = items[index]
  const { file } = item
  let result: Awaited<ReturnType<NonNullable<ChatApi['uploadChatAttachment']>>>
  if (recovery && item.copyId && api.copyChatInput) {
    try {
      result = await api.copyChatInput({
        ...session.scope,
        taskId: recovery.taskId,
        id: item.copyId,
        draftId: session.draftId
      })
    } catch {
      return ''
    }
    if (!result.ok) {
      items[index] = { name: item.name, issue: 'missing' }
      session.update({ items: [...items] })
      return uploadReason(result.errorMsg) || null
    }
  } else {
    if (!file || !api.uploadChatAttachment) {
      throw new Error('Attachment or upload API unavailable')
    }
    const again = translate('roan.removeAndSelectAgain', 'Remove and select again.')
    const before = attachmentError(items.length, file.size)
    if (before) {
      return before + again
    }
    let bytes: Uint8Array<ArrayBuffer>
    try {
      bytes = new Uint8Array(await file.arrayBuffer())
    } catch {
      return again
    }
    if (!current()) {
      throw new Error('Draft changed while reading the attachment')
    }
    const after = attachmentError(items.length, bytes.byteLength)
    if (after || bytes.byteLength !== file.size) {
      return (
        (after ||
          translate('roan.fileSizeChangedWhileReading', 'File size changed while reading.')) + again
      )
    }
    try {
      result = await api.uploadChatAttachment({
        ...session.scope,
        name: item.name,
        mime: file.type || 'application/octet-stream',
        bytes,
        draftId: session.draftId
      })
    } catch {
      return ''
    }
    if (!result.ok) {
      return uploadReason(result.errorMsg)
    }
  }
  if (
    !result.id ||
    recovery?.sourceIds.includes(result.id) ||
    (recovery && result.draftId === recovery.taskId) ||
    items.some((other) => other.id === result.id) ||
    !(result.draftId || session.draftId) ||
    (session.draftId && result.draftId && result.draftId !== session.draftId)
  ) {
    return ''
  }
  session.draftId = result.draftId || session.draftId
  session.requestKey = undefined
  items[index] = {
    name: item.name,
    id: result.id,
    ...(session.drafts && session.parent && file ? { file } : {}),
    ...(item.context ? { context: true } : {})
  }
  session.update({ items: [...items] })
  return null
}

export async function remove(session: DraftSession, api: ChatApi, item: Item): Promise<void> {
  if (session.state.busy || !session.state.items.includes(item)) {
    return
  }
  session.update({ busy: translate('roan.removing', 'Removing…') })
  try {
    if (item.id) {
      const result = await api.removeChatAttachment?.({ ...session.scope, id: item.id })
      if (!result?.ok) {
        throw new Error('Could not remove the draft attachment')
      }
      session.requestKey = undefined
    }
    const items = session.state.items.filter((other) => other !== item)
    if (!items.some((other) => other.id)) {
      session.draftId = undefined
    }
    session.update({ items, error: '' })
  } catch {
    session.update({
      error: translate(
        'roan.couldntRemoveAttachmentItsStillInTheDraft',
        'Couldn’t remove attachment. It’s still in the draft. Retry.'
      )
    })
  } finally {
    session.update({ busy: '' })
  }
}
