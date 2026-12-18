import { createHash, type Hash } from 'node:crypto'
import type SyncDatabase from '../../../sqlite/sync-database'
import { asRecord } from '../../parsing/session-record-fields'
import type { RoanJournalCaptureResume } from './roan-journal-sqlite-protocol'
import {
  VISIBLE_MESSAGE_WHERE,
  type RoanJournalVisibleMessages
} from './session-scanner-roan-journal-sqlite-read'

const ROAN_JOURNAL_PREFIX_HASH_VERSION = 'roan-journal-prefix-v1'

export type RoanJournalPrefixScope = RoanJournalVisibleMessages & {
  db: SyncDatabase
  args: { roanSessionId: string }
  tailSeqColumn: string
}

export function verifyRoanJournalPrefixHash(
  scope: RoanJournalPrefixScope & { resume: RoanJournalCaptureResume }
): Hash | null {
  const { header, floorClause, resume } = scope
  const prefixRows = scope.db
    .prepare(
      `SELECT item_id, sequence, sequence_index, ordinal, revision${scope.tailSeqColumn}
       FROM journal_items
       WHERE ${VISIBLE_MESSAGE_WHERE}${floorClause} AND sequence <= ?
       ORDER BY sequence ASC, sequence_index ASC, ordinal ASC`
    )
    .iterate(scope.args.roanSessionId, header.epoch, ...scope.floorParams, resume.afterSequence)
  const hasher = createRoanJournalPrefixHasher(header.epoch, scope.contextFloor)
  for (const raw of prefixRows) {
    updateRoanJournalPrefixHash(hasher, asRecord(raw))
  }
  return hasher.copy().digest('hex') === resume.prefixHash ? hasher : null
}

export function createRoanJournalPrefixHasher(epoch: string, contextFloor: number | null): Hash {
  return createHash('sha256')
    .update(ROAN_JOURNAL_PREFIX_HASH_VERSION)
    .update('\0')
    .update(epoch)
    .update('\0')
    .update(contextFloor === null ? '' : String(contextFloor))
}

export function updateRoanJournalPrefixHash(
  hasher: Hash,
  row: Record<string, unknown> | null
): void {
  const itemId = typeof row?.item_id === 'string' ? row.item_id : ''
  const sequence = Number(row?.sequence ?? 0)
  const sequenceIndex = Number(row?.sequence_index ?? 0)
  const ordinal = Number(row?.ordinal ?? 0)
  const effectiveRevision = Math.max(Number(row?.revision ?? 0), Number(row?.tail_seq ?? 0))
  hasher
    .update('\0')
    .update(itemId)
    .update('\0')
    .update(String(sequence))
    .update('\0')
    .update(String(sequenceIndex))
    .update('\0')
    .update(String(ordinal))
    .update('\0')
    .update(String(effectiveRevision))
}
