import {
  isStructuredAgentSessionStopNote,
  STOP_NOTE_CANCELLATION_REQUESTED
} from '../../../../../../shared/agent-session/view/structured-agent-session-stop-note-identity'
import type {
  NativeChatBlock,
  NativeChatMessage
} from '../../../../../../shared/native-chat/native-chat-types'
import { deriveNativeChatRowContent } from '../../../../../../shared/native-chat/transcript/row-content/native-chat-row-content'
import { withoutSentImagePromptMarkers } from '../../../../../../shared/native-chat/transcript/images/native-chat-sent-image-prompt-markers'
import { nativeChatBlocksInOwnWords } from '../../../../../../shared/native-chat/transcript/pending-sends/native-chat-stopped-before-start'
import { nativeChatStoppedBeforeStartLabel } from './native-chat-stopped-before-start-row'
import { translate } from '../../../../i18n/i18n'
import type { Translate } from '../../../../i18n/use-translate'

/** A row's blocks as it draws them, with ROAN IDE's stopped-send line in the reader's words. */
export function nativeChatMessageRowBlocks(
  message: NativeChatMessage,
  t: Translate = translate
): NativeChatBlock[] {
  const [block] = message.blocks
  if (
    message.blocks.length === 1 &&
    block?.type === 'text' &&
    block.text === STOP_NOTE_CANCELLATION_REQUESTED &&
    isStructuredAgentSessionStopNote(message.id)
  ) {
    return [{ ...block, text: t('roan.cancellationRequested', 'Cancellation requested') }]
  }
  return nativeChatBlocksInOwnWords(
    withoutSentImagePromptMarkers(message),
    nativeChatStoppedBeforeStartLabel(t)
  )
}

/** The words an agent row draws and copies; Copy exists only where these do. */
export function nativeChatAgentRowWords(message: NativeChatMessage, t?: Translate): string {
  // A thought heading a run reads inside it, so the row has no words of its own.
  return message.role === 'reasoning'
    ? ''
    : deriveNativeChatRowContent(nativeChatMessageRowBlocks(message, t)).markdown
}

/** Whether an agent row draws images: a response with no words can still hold its turn's actions. */
export function nativeChatAgentRowHasImages(message: NativeChatMessage, t?: Translate): boolean {
  return (
    message.role !== 'reasoning' &&
    deriveNativeChatRowContent(nativeChatMessageRowBlocks(message, t)).hasImages
  )
}
