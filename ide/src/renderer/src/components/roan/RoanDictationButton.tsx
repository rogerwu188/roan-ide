import type { RefObject } from 'react'
import { NativeChatDictationButton } from '../native-chat/composer/controls/NativeChatDictationButton'
import { useNativeChatDictation } from '../native-chat/composer/editor/use-native-chat-dictation'

export function RoanDictationButton({
  input,
  disabled,
  compact
}: {
  input: RefObject<HTMLTextAreaElement | null>
  disabled: boolean
  compact?: boolean
}): React.JSX.Element {
  const dictation = useNativeChatDictation(input, disabled)
  return (
    <NativeChatDictationButton
      compact={compact}
      disabled={dictation.dictationDisabled}
      isDictating={dictation.isDictating}
      isHoldMode={dictation.isDictationHoldMode}
      onToggle={dictation.toggleDictation}
      onHoldStart={dictation.startHoldDictation}
      onHoldEnd={dictation.stopHoldDictation}
    />
  )
}
