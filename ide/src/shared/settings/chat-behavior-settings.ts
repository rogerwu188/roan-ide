import type { NativeChatEscapeStopBehavior } from '../native-chat/input/composer/native-chat-escape-stop'
import type { HideablePaneHeaderButton } from '../workspace-layout/pane-header-buttons'
import type { NativeChatSendShortcut } from '../native-chat/input/composer/native-chat-send-shortcut'
export type ChatBehaviorSettings = {
  /** Resume working structured chats after restart; on for new profiles, off for profiles that predate the default. Off still lists them for review before token spending. */
  nativeChatResumeWorkOnRestart?: boolean
  /** Queue follow-ups while the agent works on capable hosts; off for new profiles, on for older ones. */
  nativeChatQueueFollowUps?: boolean
  nativeChatEscapeToStop?: NativeChatEscapeStopBehavior
  paneHeaderHiddenButtons?: HideablePaneHeaderButton[]
  nativeChatSendShortcut?: NativeChatSendShortcut
  /** Teach newly started native chats to create inline visuals; absent means on. */
  nativeChatInlineVisuals?: boolean
  nativeChatNumberLinks?: boolean
  /** Hovering a web link in chat fetches the page to preview it; absent means on. GitHub cards ignore this. */
  nativeChatLinkPreviews?: boolean
  /** Spellcheck and autocorrect (system text replacement) in the chat composer; absent means on. */
  nativeChatComposerSpellcheck?: boolean
  /** A card under a chat turn that opened a pull request; absent means on. */
  nativeChatOpenedPullRequests?: boolean
}
