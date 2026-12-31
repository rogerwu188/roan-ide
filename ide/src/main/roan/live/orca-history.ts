import {
  buildRoanJournalSessionPath,
  ORCA_DEVIN_PREFIX
} from '../../../shared/ai-vault/session-display/roan-journal-session-path'
import { agentSessionRefusalError } from '../../../shared/agent-session/failures/agent-session-wire-refusals'
import { readRoanJournalVisibleMessages } from '../../ai-vault/scanners/roan-journal/session-scanner-roan-journal-sqlite-read'
import { readOpenCodeDatabase } from '../../ai-vault/scanners/opencode/sqlite/session-scanner-opencode-sqlite-open'
import { getStructuredAgentSessionHost } from '../../native-chat/agent-session-wire/host/structured-agent-session-registry'
import type { JournalReplacementItem } from '../../native-chat/agent-session-journal/context-epochs/journal-epoch-replacement'
import { adoptedSourceFolder } from '../../native-chat/agent-session-journal/history-import/adopted-source-folder'
import { MAX_LEGACY_IMPORT_RETAINED_BYTES } from '../../native-chat/agent-session-journal/history-import/journal-transcript-import-limits'
import type { StructuredAgentSessionAdoptionInput } from '../../runtime/agent-session/ownership/structured-agent-session-adoption-transcript'
import type { PoolProvider } from '../../../shared/roan/pool-selection'
import type SyncDatabase from '../../sqlite/sync-database'
import { recentHistory } from './history'
import { orcaJournalPaths, orcaJournalLookup } from './orca-journals'
import { usesPool } from './live-source'

// The renderer supplies only an id. Resolve it in an installed Orca journal and verify
// the provider, visibility and execution host again at import time.
function lookup(db: SyncDatabase, agent: PoolProvider, id: string) {
  const embedded = id.startsWith(ORCA_DEVIN_PREFIX)
  const source: PoolProvider | 'devin' = embedded ? 'devin' : agent
  const nativeId = embedded ? id.slice(ORCA_DEVIN_PREFIX.length) : id
  const row = db
    .prepare(`SELECT session_id FROM agent_session_records
    WHERE (session_id = ? OR adopted_native_id = ?)
    AND json_extract(record_json, '$.location.executionHostId') = 'local'
    AND json_extract(record_json, '$.location.wslDistro') IS NULL
    AND json_extract(record_json, '$.provider') = ?
    ORDER BY session_id = ? DESC LIMIT 1`)
    .get(nativeId, nativeId, source, nativeId)
  if (typeof row?.session_id !== 'string') {
    return null
  }
  const roanSessionId = row.session_id
  const visible = readRoanJournalVisibleMessages(db, { roanSessionId })
  if (!visible || visible.header.nativeId !== nativeId || visible.header.provider !== source) {
    return null
  }
  return { roanSessionId, header: visible.header, source } as const
}

export async function findOrcaAdoption(input: StructuredAgentSessionAdoptionInput) {
  const { agent, providerSessionId, workspaceCwd } = input
  if (
    !usesPool(agent) ||
    getStructuredAgentSessionHost()?.deps.store.deletedChats.hasConversation({
      provider: agent,
      providerSessionId
    })
  ) {
    return null
  }
  for (const dbPath of orcaJournalPaths()) {
    const match = readOpenCodeDatabase({
      dbPath,
      read: (db) => lookup(db, agent, providerSessionId)
    })
    if (!match) {
      continue
    }
    const { header, roanSessionId } = match
    const folder = header.cwd
      ? await adoptedSourceFolder(workspaceCwd, header.cwd, undefined, agent)
      : workspaceCwd
    if (!folder) {
      throw agentSessionRefusalError('agent_session_identity_required', {
        reason: 'transcriptUnreadable',
        otherFolder: true
      })
    }
    return {
      accountHome: input.selectedAccountHome,
      transcriptPath: buildRoanJournalSessionPath(dbPath, roanSessionId),
      conversationName: input.conversationName ?? header.conversationName ?? undefined,
      folder
    }
  }
  return null
}

export function readOrcaItems(filePath: string, agent: string, id: string, signal?: AbortSignal) {
  const source = orcaJournalLookup()(filePath)
  if (!source || !usesPool(agent)) {
    return null
  }
  return readOpenCodeDatabase({
    dbPath: source.dbPath,
    read(db) {
      return importOrcaJournal(db, agent, id, source.roanSessionId, signal)
    }
  })
}

export function importOrcaJournal(
  db: SyncDatabase,
  agent: PoolProvider,
  id: string,
  roanSessionId: string,
  signal?: AbortSignal
): JournalReplacementItem[] {
  const match = lookup(db, agent, id)
  if (match?.roanSessionId !== roanSessionId) {
    throw agentSessionRefusalError('agent_session_identity_required', {
      reason: 'transcriptNotFound'
    })
  }
  const items: JournalReplacementItem[] = []
  let budget = MAX_LEGACY_IMPORT_RETAINED_BYTES
  for (const entry of recentHistory(db, roanSessionId, match.source)) {
    signal?.throwIfAborted()
    budget -= Buffer.byteLength(entry.text) + 256
    if (budget < 0) {
      break
    }
    items.push({
      ownerFence: 0,
      identity: {
        provider: 'legacy',
        agent,
        sessionId: id,
        recordId: `orca-${entry.ordinal}-${entry.index}`
      },
      observedAt: entry.observedAt,
      body: {
        kind: 'message',
        role: entry.role,
        blocks:
          entry.role === 'tool'
            ? [{ type: 'tool-result', output: entry.text }]
            : [{ type: 'text', text: entry.text }]
      }
    })
  }
  if (!items.some(({ body }) => body.kind === 'message' && body.role !== 'tool')) {
    throw agentSessionRefusalError('agent_session_identity_required', {
      reason: 'transcriptUnreadable'
    })
  }
  return items.toReversed()
}
