import { overlayEnvironmentVariables } from '../../shell/launch/environment-overlay'

export const CLAUDE_ENTRYPOINT_ENV = 'CLAUDE_CODE_ENTRYPOINT'
const ROAN_CLAUDE_CHAT_ENTRYPOINT = 'roan'

/** Only structured chats own this identity; other Claude processes retain their CLI default. */
export function withRoanClaudeChatEntrypoint(
  env: Readonly<Record<string, string>>,
  platform: NodeJS.Platform
): Record<string, string> {
  return overlayEnvironmentVariables(
    env,
    { [CLAUDE_ENTRYPOINT_ENV]: ROAN_CLAUDE_CHAT_ENTRYPOINT },
    platform
  )
}
