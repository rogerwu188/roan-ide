import { useStructuredNativeChatSubmitReveal as useSubmitReveal } from './pane/actions/use-structured-native-chat-submit-reveal'
import { useStructuredAgentSessionStartFailureFacts } from '@/components/native-chat/messages/notices/use-structured-agent-session-start-failure-facts'
import { useStructuredAgentSessionDeliveryNotices } from '@/components/native-chat/session/structured/delivery/use-structured-agent-session-delivery-notices'
import { dispatchWasWithdrawn } from '../../../../shared/agent-session/requests/structured-agent-session-dispatch-rejection'
import { structuredAgentLabel } from '@/lib/agent-session/launch/structured-agent-session-launch-label'
import { usePoolLogin } from './host-access/use-pool-login'
import { useNativeChatHostOutage } from '@/components/native-chat/host-access/use-native-chat-host-outage'
import { useNativeChatHostOutageNotice } from '@/components/native-chat/host-access/use-native-chat-host-outage-notice'
import { useNativeChatComposerError } from './composer/controls/use-native-chat-composer-notice'
import { useStructuredChatLiveSession } from './session/structured/use-structured-chat-live-session'
import { useNativeChatHostSendGate } from '@/components/native-chat/host-access/use-native-chat-host-send-gate'
import { structuredAgentSessionReadFailureNotice } from '@/components/native-chat/messages/notices/structured-agent-session-read-failure-notice'
import {
  selectNativeChatViewState,
  structuredChatHistoryPhase
} from './session/status/native-chat-view-state'
import { useRef } from 'react'
import type { useNativeChatProvisionalLaunch } from './host-access/use-native-chat-provisional-launch'
import { useStructuredAgentSession } from './session/structured/use-structured-agent-session'
import type { NativeChatStructuredViewProps } from './native-chat-view-types'
import { structuredAgentSessionDraftScopeKey } from '@/components/native-chat/drafts/native-chat-draft-scope'
import { nativeChatQueueFollowUps } from '../../../../shared/native-chat/input/composer/native-chat-follow-up-behavior'
import { botQueueFollowUps } from '../../../../shared/bots/bot-follow-up-behavior'
import { useBotForChat } from '../bots/bot-workspace'
import { useNativeChatTabVisualOwner } from './media/visuals/native-chat-visual-owner'
import type { NativeChatComposerHandle } from './composer/native-chat-composer-types'
import { chatPaneKey } from '../../../../shared/agent-session/view/structured-agent-session-projection'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useNativeChatRewindHost } from './messages/actions/use-native-chat-rewind-host'
import { useStructuredAgentSessionHostExecution } from '@/components/native-chat/session/status/structured-agent-session-status-hooks'

export function useNativeChatStructuredSessionController(
  props: Omit<NativeChatStructuredViewProps, 'mode'>,
  provisionalLaunch: ReturnType<typeof useNativeChatProvisionalLaunch>
) {
  // The host's own word on whether the provider child has answered startup yet.
  const hostExecution = useStructuredAgentSessionHostExecution(props.sessionId, props.target)
  const activeAgent = hostExecution.agent ?? props.agent
  const activeProps = activeAgent === props.agent ? props : { ...props, agent: activeAgent }
  const paneKey = chatPaneKey(props.sessionId)
  const isBotChat =
    useBotForChat(useNativeChatTabVisualOwner(props.target, props.sessionId, props.tabId)) !== null
  // Chat-wide preference, or the bots' own in a bot's chat; an alternate send flips it for one message.
  const queueFollowUps = useAppStoreKey('settings', (settings) =>
    isBotChat ? botQueueFollowUps(settings) : nativeChatQueueFollowUps(settings)
  )
  const composerRef = useRef<NativeChatComposerHandle>(null)
  // Paste target while a question card replaces the composer.
  const questionAnswerInputRef = useRef<HTMLTextAreaElement>(null)
  const { rewindHost, focusComposer } = useNativeChatRewindHost(activeProps, composerRef)
  const controller = useStructuredAgentSession({
    ...activeProps,
    // Why: Stop and a queued card's Edit give text back to the conversation's draft, as the composer keeps it.
    composerScopeKey: structuredAgentSessionDraftScopeKey(props.sessionId),
    queueFollowUps,
    hostStopping: hostExecution.stopping,
    hostOptionStamp: hostExecution.optionStamp,
    providerStarting: hostExecution.phase === 'starting',
    // A start's own verdict (a signed-out agent) exists only once that start is proven.
    providerRunning: hostExecution.phase === 'ready',
    rewind: rewindHost,
    transportEnabled: provisionalLaunch.transportEnabled,
    ...(provisionalLaunch.launch ? { launch: provisionalLaunch.launch } : {})
  })
  const historyPhase = structuredChatHistoryPhase(provisionalLaunch, controller)
  const hostOutage = useNativeChatHostOutage(props.target)
  const hostNotice = useNativeChatHostOutageNotice(hostOutage)
  const { composerError, reportComposerError } = useNativeChatComposerError(
    controller.commandRefusalCauses,
    props.sessionId,
    hostNotice?.text
  )
  const session = useStructuredChatLiveSession(
    controller,
    historyPhase,
    props.sessionId,
    activeAgent,
    hostOutage === null
  )
  const hostSendGate = useNativeChatHostSendGate(props.target, activeAgent, hostOutage)
  const hostHeld = hostSendGate.sendBlockedReason !== null
  // A lost contact is the host notice's to say; the read adds only a refusal the host sent.
  const readFailure =
    controller.status === 'error' && !(hostOutage && !controller.readRefusal)
      ? structuredAgentSessionReadFailureNotice(controller.readRefusal)
      : null
  // Final read refusal replaces the pane because no existing action can succeed.
  const viewState = selectNativeChatViewState(session, { readRetries: readFailure?.final !== true })
  const agentLabel = structuredAgentLabel(activeAgent)
  const submits = useSubmitReveal(controller, provisionalLaunch.retry, hostHeld, focusComposer)
  const needsFailureFacts =
    submits.queuedMessages.cards.some((card) => card.state === 'returned') ||
    controller.submissions.some(
      (submission) => submission.dispatchState === 'rejected' && !dispatchWasWithdrawn(submission)
    )
  const startFailures = useStructuredAgentSessionStartFailureFacts(
    controller.journalItems,
    needsFailureFacts || activeAgent === 'claude' || activeAgent === 'antigravity',
    controller.submissions
  )
  const deliveryNotices = useStructuredAgentSessionDeliveryNotices({
    ...controller,
    startFailures,
    agentName: agentLabel
  })
  const readyToSend = usePoolLogin(
    props.sessionId,
    props.target.kind === 'local' && (activeAgent === 'claude' || activeAgent === 'codex'),
    composerRef
  )
  return {
    hostExecution,
    paneKey,
    composerRef,
    questionAnswerInputRef,
    focusComposer,
    controller,
    activeProps,
    activeAgent,
    historyPhase,
    hostOutage,
    hostNotice,
    composerError,
    reportComposerError,
    session,
    hostSendGate,
    hostHeld,
    readFailure,
    viewState,
    agentLabel,
    submits,
    startFailures,
    deliveryNotices,
    readyToSend
  }
}
