import { useStructuredPromptResponseHold } from './prompts/use-structured-prompt-response-hold'
import { dispatchWasWithdrawn } from '../../../../shared/agent-session/requests/structured-agent-session-dispatch-rejection'
import { structuredAgentLabel } from '@/lib/agent-session/launch/structured-agent-session-launch-label'
import { useStructuredAgentSessionStartFailureFacts } from '@/components/native-chat/messages/notices/use-structured-agent-session-start-failure-facts'
import { useStructuredAgentSessionDeliveryNotices } from '@/components/native-chat/session/structured/delivery/use-structured-agent-session-delivery-notices'
import { structuredAgentSessionReadFailureNotice } from '@/components/native-chat/messages/notices/structured-agent-session-read-failure-notice'
import type { useNativeChatStructuredSessionController } from './use-native-chat-structured-session-controller'
import type { useNativeChatHostOutage } from './host-access/use-native-chat-host-outage'
import type { useStructuredNativeChatSubmitReveal } from './pane/actions/use-structured-native-chat-submit-reveal'
import type { NativeChatStructuredViewProps } from './native-chat-view-types'

export function useChatDeliveryStatus(
  activeAgent: NativeChatStructuredViewProps['agent'],
  controller: ReturnType<typeof useNativeChatStructuredSessionController>['controller'],
  submits: ReturnType<typeof useStructuredNativeChatSubmitReveal>,
  hostOutage: ReturnType<typeof useNativeChatHostOutage>
) {
  const agentLabel = structuredAgentLabel(activeAgent)
  const promptResponse = useStructuredPromptResponseHold(submits.respond)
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
  // A lost contact is the host notice's to say; the read adds only a refusal the host sent.
  const readFailure =
    controller.status === 'error' && !(hostOutage && !controller.readRefusal)
      ? structuredAgentSessionReadFailureNotice(controller.readRefusal)
      : null
  return { agentLabel, promptResponse, startFailures, deliveryNotices, readFailure }
}
