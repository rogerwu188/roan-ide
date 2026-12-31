import { getRoanAuthState } from '@/components/roan/roan-auth-state'
import type { AiVaultSession } from '../../../../../../shared/ai-vault/contracts/ai-vault-types'
import {
  isRoanJournalSessionPath,
  ORCA_DEVIN_PREFIX
} from '../../../../../../shared/ai-vault/session-display/roan-journal-session-path'

// Only unowned local Orca journals can borrow a site chat. Keep the original row for previews.
export function sessionForChat(session: AiVaultSession): AiVaultSession {
  if (
    session.agent !== 'devin' ||
    session.structuredSession ||
    session.executionHostId !== 'local' ||
    !isRoanJournalSessionPath(session.filePath)
  ) {
    return session
  }
  const pool = getRoanAuthState().pool
  const agent = pool?.mode === 'live' && pool.providers[0]
  return agent ? { ...session, agent, sessionId: ORCA_DEVIN_PREFIX + session.sessionId } : session
}
