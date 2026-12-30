import type { JSONContent } from '@tiptap/react'
import { basename } from '@/lib/path'
import {
  readRuntimeFileBytes,
  previewableBinaryMimeType
} from '@/runtime/files/reads/runtime-paged-file-read'
import { chatImageAccess, userNamedFileAccess } from '@/lib/files/access/local-file-access'
import { readBrowserAttachmentFile } from '@/lib/files/drop/browser-attachment-files'
import { MAX_CHAT_ATTACHMENT_BYTES, MAX_DRAFT_FILES } from '../../../../../shared/roan/chat-limits'
import { imageReferenceToken } from '../../../../../shared/native-chat/attachments/native-chat-image-reference'
import { projectNativeChatTranscriptMessages } from '../../../../../shared/native-chat/transcript/native-chat-transcript-projection'
import {
  compareNativeChatDisplayMessages,
  orderNativeChatDisplayMessages
} from '../../../../../shared/native-chat/transcript/messages/native-chat-message-order'
import { readNativeChatComposerDraft } from '../drafts/native-chat-composer-draft-store'
import { nativeChatPendingAttachmentSnapshot } from '../attachments/chips/native-chat-pending-attachment-cache'
import { nativeChatLaunchPromptDraftScopeKey } from '../drafts/native-chat-launch-draft-source'
import { FILE_REFERENCE_NODE } from '../composer/editor/native-chat-prompt-document-text'
import {
  nativeChatPastedTextToken,
  NATIVE_CHAT_PASTED_TEXT_TOKEN
} from '../paste/native-chat-pasted-text-reference'
import type { NativeExecutionInfo } from './NativeExecutionArea'
import type { PoolEntry, PoolHistoryMessage } from '../../roan/pool-workspace'

export async function poolHandoff(execution: NativeExecutionInfo): Promise<PoolEntry> {
  const { worktreeId, hostId, messages, agent } = execution
  const scope =
    execution.scope ??
    nativeChatLaunchPromptDraftScopeKey(worktreeId ?? '', agent, hostId ?? 'local')
  const source = readNativeChatComposerDraft(scope)
  if (nativeChatPendingAttachmentSnapshot(scope).length) throw Error()
  const attachments = new Map<string, { image: boolean; connectionId?: string }>()
  function attach(path: string, image = false, connectionId?: string) {
    if (!path) throw Error()
    attachments.set(path, { image, connectionId })
    return basename(path)
  }

  // Use the same conversation and order as the transcript, excluding hidden harness and worker rows.
  const conversation = projectNativeChatTranscriptMessages(
    messages ?? [],
    compareNativeChatDisplayMessages,
    orderNativeChatDisplayMessages
  )
  const history: PoolHistoryMessage[] = []
  for (const message of conversation) {
    const { role, roanNotice, tookOver } = message
    if (roanNotice) {
      if (roanNotice === 'took-over' && tookOver?.goal?.trim()) {
        history.push({ role: 'user', text: tookOver.goal })
      }
      continue
    }
    if (role !== 'user' && role !== 'assistant') {
      continue
    }
    if (role === 'user' && (message.from || message.automationRun)) {
      continue
    }
    // Only user attachments are file sources. Never interpret a path in model output as a file.
    const content = message.blocks
      .flatMap((block) => {
        if (block.type === 'text' && !block.failure && !block.roanStop) {
          return [block.text]
        }
        if (role === 'user' && block.type === 'image-ref' && block.path) {
          return [attach(block.path, true)]
        }
        return []
      })
      .join('\n')
    if (content.trim()) {
      history.push({ role, text: content })
    }
  }
  let prompt = source.text
  for (const image of source.images) {
    const name = attach(image.path, true, image.connectionId)
    prompt = prompt.replaceAll(imageReferenceToken(image.id), () => name)
  }
  for (const [id, path] of Object.entries(source.pastedTextFiles ?? {})) {
    const token = nativeChatPastedTextToken(id)
    if (prompt.includes(token)) prompt = prompt.replaceAll(token, attach(path))
  }
  if (NATIVE_CHAT_PASTED_TEXT_TOKEN.test(prompt)) throw Error()
  function collect(node: JSONContent) {
    if (node.type === FILE_REFERENCE_NODE) {
      const { path, token } = node.attrs ?? {}
      if (typeof path === 'string' && typeof token === 'string' && prompt.includes(token)) {
        const name = attach(path)
        prompt = prompt.replaceAll(token, () => '@' + name)
      }
    }
    node.content?.forEach(collect)
  }
  if (source.document) collect(source.document)
  if (attachments.size > MAX_DRAFT_FILES) throw Error()
  const files: File[] = []
  for (const [filePath, { image, connectionId }] of attachments) {
    const file = readBrowserAttachmentFile(filePath)
    if (file) {
      files.push(file)
      continue
    }
    if (!hostId || (source.owner && source.owner.executionHostId !== hostId)) throw Error()
    const result = await readRuntimeFileBytes(
      {
        target: hostId.startsWith('runtime:')
          ? { kind: 'environment', environmentId: hostId.slice('runtime:'.length) }
          : { kind: 'local' },
        connectionId: connectionId ?? (hostId.startsWith('ssh:') ? hostId.slice(4) : undefined),
        filePath,
        worktreeId,
        access: image ? chatImageAccess() : userNamedFileAccess()
      },
      MAX_CHAT_ATTACHMENT_BYTES
    )
    if (result.kind !== 'ok') throw Error()
    files.push(
      new File([result.bytes], basename(filePath), {
        type: previewableBinaryMimeType(filePath) ?? 'application/octet-stream'
      })
    )
  }
  if (
    readNativeChatComposerDraft(scope) !== source ||
    nativeChatPendingAttachmentSnapshot(scope).length
  )
    throw Error()
  return { worktreeId, prompt, history, files }
}
