import { translate } from '@/i18n/i18n'
import { agentMainAgentVerdict } from '../../../../shared/agent-status/lifecycle/agent-main-agent-verdict'
import type { AgentStatusEntry } from '../../../../shared/agent-status/contracts/agent-status-types'

type ChatEntry = Pick<AgentStatusEntry, 'state' | 'mainAgent' | 'interrupted'> &
  Partial<Pick<AgentStatusEntry, 'programStatus'>>

export function chatVerdictText(entry: ChatEntry, t = translate) {
  const verdict = agentMainAgentVerdict(entry)
  if (entry.state !== 'done' && verdict !== 'failure' && verdict !== 'interruption') return null
  switch (verdict) {
    case 'failure': {
      const failure = entry.mainAgent?.failure
      if (/rate_limit|quota|usage_limit/i.test(failure?.error ?? '')) {
        return t(
          'roan.chatRetryLimit',
          'Request limit reached. Wait a little or choose another model.'
        )
      }
      if (/unauthorized|authentication|invalid_token/i.test(failure?.error ?? '')) {
        return t('roan.chatRetryAuth', 'Sign-in expired. Sign in again and retry.')
      }
      const reason = (failure?.message || entry.programStatus?.message)
        ?.trim()
        .replace(/[。.]$/, '')
      if (reason && !/\bfailed\b/i.test(reason)) {
        return t('roan.chatRetryReason', '{{reason}}. Check the chat and try again.', { reason })
      }
      return t(
        'roan.chatFailedRetry',
        'Reply failed. Open the chat to check the error and try again.'
      )
    }
    case 'interruption':
      return t(
        'roan.chatDisconnected',
        'The connection dropped. Check your network and send again.'
      )
    case 'superseded':
      return t('roan.chatInterrupted', 'Reply interrupted. Send a message to continue.')
    case 'cancellation':
      return t('roan.chatStopped', 'You stopped this reply.')
    case 'unconfirmed':
      return t(
        'roan.chatUnconfirmed',
        'Reply status unknown. Check the conversation before retrying.'
      )
    default:
      return null
  }
}
