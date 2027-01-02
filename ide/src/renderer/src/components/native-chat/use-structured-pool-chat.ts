import { useLiveQuotaReturn } from './host-access/use-live-quota-return'
import { usePoolChat } from './host-access/use-pool-chat'
import { structuredAgentSessionDraftScopeKey } from './drafts/native-chat-draft-scope'
import type { useNativeChatStructuredSessionController } from './use-native-chat-structured-session-controller'
import type { useNativeChatFileLinkContext } from './links/actions/use-native-chat-file-link-context'
import type { useBotChatOwner } from '../bots/use-bot-chat-identity'
import type { NativeChatStructuredViewProps } from './native-chat-view-types'

export function useStructuredPoolChat(
  props: Pick<NativeChatStructuredViewProps, 'sessionId' | 'target'>,
  { activeAgent, controller, session }: ReturnType<typeof useNativeChatStructuredSessionController>,
  ownerWorktreeId: ReturnType<typeof useBotChatOwner>['ownerWorktreeId'],
  fileLinkContext: ReturnType<typeof useNativeChatFileLinkContext>
) {
  const pool = usePoolChat({
    local: props.target.kind === 'local',
    agent: activeAgent,
    scope: structuredAgentSessionDraftScopeKey(props.sessionId),
    worktreeId: ownerWorktreeId ?? fileLinkContext?.worktreeId,
    worktreePath: fileLinkContext?.worktreePath,
    messages: session.messages
  })
  const liveResend = useLiveQuotaReturn(
    props.sessionId,
    activeAgent,
    !pool && props.target.kind === 'local',
    controller.journalItems,
    controller.submissions
  )
  const waitSession =
    !pool && props.target.kind === 'local' && (activeAgent === 'claude' || activeAgent === 'codex')
      ? props.sessionId
      : null
  return { pool, liveResend, waitSession }
}
