import { useRef, type RefObject } from 'react'
import { NativeChatAttachButton } from '../native-chat/composer/controls/NativeChatAttachButton'
import { RoanDictationButton } from './RoanDictationButton'
import type { ChatDraft } from './project-chat'

/** Both pool composers keep the file picker and mic together, even without a selected project. */
export function RoanComposerTools({
  draft,
  input,
  disabled,
  canAttach,
  current
}: {
  draft: ChatDraft
  input: RefObject<HTMLTextAreaElement | null>
  disabled: boolean
  canAttach: boolean
  current: () => boolean
}): React.JSX.Element {
  const picker = useRef<HTMLInputElement>(null)
  const api = window.api.roan
  return (
    <>
      <input
        hidden
        multiple
        type="file"
        ref={picker}
        onChange={(event) => {
          const files = Array.from(event.target.files ?? [])
          event.target.value = ''
          if (files.length && canAttach && !disabled && current()) {
            void draft.upload(api, files, current)
          }
        }}
      />
      <NativeChatAttachButton
        disabled={disabled || !canAttach || !api.uploadChatAttachment}
        onAttach={() => picker.current?.click()}
      />
      <RoanDictationButton input={input} disabled={disabled} />
    </>
  )
}
