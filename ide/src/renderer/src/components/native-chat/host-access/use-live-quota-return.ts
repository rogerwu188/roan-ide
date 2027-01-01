import { useEffect } from 'react'
import { getRoanAuthState, useRoanAuth } from '@/components/roan/roan-auth-state'
import { markQuotaExhausted } from '@/components/roan/member-quota'
import { canUsePoolExecutor, isPoolChat } from '../../../../../shared/roan/execution-policy'
import { agentJournalSubmissionKey } from '../../../../../shared/agent-session/journal/agent-session-journal-item-key'
import type {
  AgentJournalRenderItem,
  AgentJournalSubmission
} from '../../../../../shared/agent-session/journal/agent-session-journal-types'
import { readWholeAgentSessionFailureFact } from '../../../../../shared/agent-session/failures/agent-session-failure'
import { structuredAgentSessionDraftScopeKey } from '../drafts/native-chat-draft-scope'
import {
  appendToNativeChatComposerDraft,
  readNativeChatComposerDraft
} from '../drafts/native-chat-composer-draft-store'
import { handBackStructuredAgentSessionMessage } from '../session/structured/delivery/structured-agent-session-message-hand-back'

// The host can record the message before the site accepts it. Only this window's
// own sends can put a draft back, never a replay of old history.
const sent = new Map<
  string,
  { owner: string; sessionId: string; draft: ReturnType<typeof readNativeChatComposerDraft> }
>()

export function rememberPoolDraft(sessionId: string, agent: string, id: string) {
  const { status } = getRoanAuthState()
  if (!status?.reviewOwner || !canUsePoolExecutor(status) || !isPoolChat(agent, 'local', status)) {
    return
  }
  const draft = readNativeChatComposerDraft(structuredAgentSessionDraftScopeKey(sessionId))
  for (const [key, record] of sent) {
    if (record.sessionId === sessionId || record.owner !== status.reviewOwner) {
      sent.delete(key)
    }
  }
  sent.set(id, { owner: status.reviewOwner, sessionId, draft })
  if (sent.size > 32) {
    sent.delete(sent.keys().next().value!)
  }
}

function latestQuotaRefusal(
  items: readonly AgentJournalRenderItem[],
  submissions: readonly AgentJournalSubmission[]
) {
  const submission = submissions.at(-1)
  if (!submission || submission.queuedMessageId) {
    return
  }
  const rejected = readWholeAgentSessionFailureFact(submission.rejection)?.memberQuota
  const key = agentJournalSubmissionKey(submission.clientMessageId)
  let refused = false
  // Claude completes a live turn with a result. Codex and failed starts reject the submission.
  for (let i = items.length - 1; i >= 0; i--) {
    const { body, itemId } = items[i]!
    if (body.kind === 'status' && body.failure?.memberQuota) {
      refused = true
    }
    if (body.kind === 'message' && body.role === 'user') {
      if (itemId === key && (refused || rejected)) {
        return { id: submission.clientMessageId, body }
      }
      return
    }
  }
  return undefined
}

export function useLiveQuotaReturn(
  sessionId: string,
  agent: string,
  local: boolean,
  items: readonly AgentJournalRenderItem[],
  submissions: readonly AgentJournalSubmission[]
) {
  const { status } = useRoanAuth()
  const owner = local && isPoolChat(agent, 'local', status) ? status?.reviewOwner : null
  const rejected = owner ? latestQuotaRefusal(items, submissions) : undefined
  const id = rejected?.id
  const body = rejected?.body
  useEffect(() => {
    if (!owner || !id || !body) {
      return
    }
    const original = sent.get(id)
    if (!original || original.owner !== owner || original.sessionId !== sessionId) {
      return
    }
    sent.delete(id)
    markQuotaExhausted(owner)
    const { draft } = original
    if (draft.text || draft.images.length) {
      appendToNativeChatComposerDraft(
        structuredAgentSessionDraftScopeKey(sessionId),
        draft,
        draft.owner,
        undefined
      )
    } else {
      handBackStructuredAgentSessionMessage(sessionId, id, body)
    }
  }, [id, body, owner, sessionId])
  return !!rejected
}
