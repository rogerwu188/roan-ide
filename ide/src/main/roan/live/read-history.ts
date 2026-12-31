import { join } from 'node:path'
import { translateMain } from '../../i18n/main-translate'
import { getProfileUserDataPath } from '../../roan-profiles/profile-storage-paths'
import SyncDatabase from '../../sqlite/sync-database'
import { recentHistory, resumeInstructions } from './history'
import type { LiveAdapter } from './live-protocol'

export function readResumeInstructions(
  sessionId: string,
  adapter: LiveAdapter,
  instructions: string,
  continuingLiveSession: boolean
) {
  try {
    const db = new SyncDatabase(join(getProfileUserDataPath(), 'agent-session-domain.db'), {
      readonly: true,
      fileMustExist: true,
      timeout: 1000
    })
    try {
      const history = recentHistory(
        db,
        sessionId,
        adapter === 'claude_code' ? 'claude' : 'codex',
        continuingLiveSession ? 'imported' : 'all'
      )
      const context = resumeInstructions(instructions, history)
      if (context) {
        return context
      }
      if (continuingLiveSession) {
        return instructions
      }
    } finally {
      db.close()
    }
  } catch {
    // Never include the transcript, a database path or an SQLite error in a provider prompt.
  }
  throw new Error(
    translateMain(
      'roan.liveHistoryUnavailable',
      'Could not load the previous conversation. Nothing was sent. Reopen the conversation or start a new chat.'
    )
  )
}
