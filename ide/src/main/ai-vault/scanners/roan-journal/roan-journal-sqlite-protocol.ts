import type {
  AiVaultAgent,
  AiVaultScanIssue,
  AiVaultSession
} from '../../../../shared/ai-vault/contracts/ai-vault-types'
import { extractString } from '../../../../shared/text/trimmed-string'
import { splitWorktreeIdForFilesystem } from '../../../../shared/worktree/id'
import type { TranscriptMessage } from '../../transcripts/session-transcript-consumers'

export type RoanJournalDiscoveryRow = {
  sessionId: string
  nativeId: string | null
  agent: AiVaultAgent
  cwd: string | null
  mtimeMs: number
  lastSequence: number
}

export type RoanJournalDiscoverValue = {
  rows: RoanJournalDiscoveryRow[]
  issues: AiVaultScanIssue[]
}

export type RoanJournalCaptureResume = {
  afterSequence: number
  prefixHash: string
}

export type RoanJournalCaptureValue = {
  session: AiVaultSession | null
  messages: TranscriptMessage[]
  mode: 'append' | 'replace'
  committedSequence: number
  prefixHash?: string
}

export type RoanJournalDiscoverRequest = {
  id: number
  kind: 'roanJournalDiscover'
  dbPath: string
  folderWorkspacePathsById?: Readonly<Record<string, string>>
}

export type RoanJournalParseRequest = {
  id: number
  kind: 'roanJournalParse'
  dbPath: string
  roanSessionId: string
  platform: NodeJS.Platform
  fullFirstUserPrompt?: boolean
  folderWorkspacePathsById?: Readonly<Record<string, string>>
}

export type RoanJournalCaptureRequest = {
  id: number
  kind: 'roanJournalCapture'
  dbPath: string
  roanSessionId: string
  platform: NodeJS.Platform
  folderWorkspacePathsById?: Readonly<Record<string, string>>
  resume?: RoanJournalCaptureResume
}

export type RoanJournalSqliteRequest =
  | RoanJournalDiscoverRequest
  | RoanJournalParseRequest
  | RoanJournalCaptureRequest

export type RoanJournalSqliteResponse =
  | {
      id: number
      ok: true
      kind: 'roanJournalDiscover'
      value: RoanJournalDiscoverValue
      maxSnapshotMs?: number
    }
  | {
      id: number
      ok: true
      kind: 'roanJournalParse'
      value: AiVaultSession | null
      maxSnapshotMs?: number
    }
  | {
      id: number
      ok: true
      kind: 'roanJournalCapture'
      value: RoanJournalCaptureValue
      maxSnapshotMs?: number
    }
  | { id: number; ok: false; error: string; maxSnapshotMs?: number }

export function isRoanJournalSqliteRequest(request: {
  kind: string
}): request is RoanJournalSqliteRequest {
  return (
    request.kind === 'roanJournalDiscover' ||
    request.kind === 'roanJournalParse' ||
    request.kind === 'roanJournalCapture'
  )
}

export function resolveRoanJournalRecordCwd(
  launchDirectory: string | null,
  workspaceId: string | null,
  workspaceKind: string | null,
  folderWorkspacePathsById?: Readonly<Record<string, string>>
): string | null {
  if (launchDirectory) {
    return launchDirectory
  }
  if (!workspaceId) {
    return null
  }
  if (workspaceKind === 'folder') {
    return extractString(folderWorkspacePathsById?.[workspaceId])
  }
  return splitWorktreeIdForFilesystem(workspaceId)?.worktreePath ?? null
}
