import { agentJournalItemKey } from '../../../shared/agent-session/journal/agent-session-journal-item-key'
import { AGENT_JOURNAL_THREAD_SCOPE } from '../../../shared/agent-session/journal/agent-session-journal-types'
import { AGENT_SESSION_TURN_NOTICE_PRESENTATION } from '../../../shared/agent-session/journal/agent-session-turn-notice'
import { liveModelLabel } from '../../../shared/roan/live-model-label'
import { translateMain } from '../../i18n/main-translate'
import type { AgentSessionJournal } from '../../native-chat/agent-session-journal/journal-store'

export async function noteLiveModelFallback(
  journal: AgentSessionJournal,
  fence: number,
  provider: string,
  requested: string,
  actual: string,
  messageId?: string
): Promise<void> {
  const identity = {
    provider: 'roan' as const,
    clientMessageId: `live-model-fallback:${messageId ?? fence}:${requested}:${actual}`
  }
  if (await journal.reads.itemBody(agentJournalItemKey(identity))) {
    return
  }
  const agent = provider === 'claude' ? 'claude' : 'codex'
  const text = translateMain(
    'roan.liveModelFallback',
    '{{from}} is currently unavailable on this site. Switched to {{to}}.',
    { from: liveModelLabel(agent, requested), to: liveModelLabel(agent, actual) }
  )
  await journal.appendItem(
    identity,
    { kind: 'status', text, tone: 'notice', presentation: AGENT_SESSION_TURN_NOTICE_PRESENTATION },
    { fence, turnScope: AGENT_JOURNAL_THREAD_SCOPE }
  )
}
