import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import { TERMINAL_SCROLLBACK_STORE_BYTE_LIMIT } from '../terminal/replay/terminal-scrollback-limits'
import type { WorkspaceSessionState } from '../workspace-session/workspace-session-state-types'
import {
  assertUnique,
  boundedArray,
  requiredRecord,
  requiredString
} from './roand-migration-dormant-value-validation'

export const MAX_ROAND_MIGRATION_SCROLLBACK_SNAPSHOTS = 512
export const MAX_ROAND_MIGRATION_SCROLLBACK_TOTAL_BYTES = 256 * 1024 * 1024
export const ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES = 128 * 1024

export const RoandMigrationIdentitySchema = lazyZodSchema(() => z.string().min(1).max(256))
export const RoandMigrationDigestSchema = lazyZodSchema(() => z.string().regex(/^[a-f0-9]{64}$/))
const SnapshotRef = lazyZodSchema(() => z.string().regex(/^v1-[a-f0-9]{32}$/))
export const RoandMigrationChunkBase64Schema = lazyZodSchema(() =>
  z
    .string()
    .max(Math.ceil(ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES / 3) * 4)
    .refine((value) => {
      try {
        return value.length > 0 && Buffer.from(value, 'base64').toString('base64') === value
      } catch {
        return false
      }
    })
)

export type RoandMigrationTerminalScrollbackSnapshot = {
  tabId: string
  leafId: string
  ref: string
  sha256: string
  byteLength: number
}

// Not strict: an older host must ignore optional fields a newer client adds.
export const RoandMigrationSnapshotChunkRequestSchema = lazyZodSchema(() =>
  z.object({
    migrationId: RoandMigrationIdentitySchema,
    manifestSha256: RoandMigrationDigestSchema,
    ref: SnapshotRef,
    offset: z.number().int().nonnegative().max(MAX_ROAND_MIGRATION_SCROLLBACK_TOTAL_BYTES),
    bytesBase64: RoandMigrationChunkBase64Schema
  })
)

export type RoandMigrationSnapshotChunkRequest = z.infer<
  typeof RoandMigrationSnapshotChunkRequestSchema
>

export type RoandMigrationSnapshotChunkResult = {
  migrationId: string
  manifestSha256: string
  ref: string
  acknowledgedOffset: number
}

export type RoandMigrationSnapshotUploadState = RoandMigrationTerminalScrollbackSnapshot & {
  receivedBytes: number
}

export function parseRoandMigrationSnapshotUploadStates(
  value: unknown,
  snapshots: readonly RoandMigrationTerminalScrollbackSnapshot[]
): RoandMigrationSnapshotUploadState[] | undefined {
  if (snapshots.length === 0) {
    return undefined
  }
  if (!Array.isArray(value) || value.length !== snapshots.length) {
    throw new Error('roand_migration_snapshot_transfer_unsupported')
  }
  return snapshots.map((expected, index) => {
    const record = requiredRecord(value[index], 'roand_migration_snapshot_state_invalid')
    if (
      record.tabId !== expected.tabId ||
      record.leafId !== expected.leafId ||
      record.ref !== expected.ref ||
      record.sha256 !== expected.sha256 ||
      record.byteLength !== expected.byteLength ||
      !Number.isSafeInteger(record.receivedBytes) ||
      Number(record.receivedBytes) < 0 ||
      Number(record.receivedBytes) > expected.byteLength
    ) {
      throw new Error('roand_migration_snapshot_state_invalid')
    }
    return { ...expected, receivedBytes: Number(record.receivedBytes) }
  })
}

export function parseRoandMigrationSnapshotChunkResult(
  value: unknown,
  request: RoandMigrationSnapshotChunkRequest
): RoandMigrationSnapshotChunkResult {
  const record = requiredRecord(value, 'roand_migration_snapshot_chunk_result_invalid')
  const acknowledgedOffset =
    request.offset + decodeRoandMigrationSnapshotChunk(request.bytesBase64).length
  if (
    record.migrationId !== request.migrationId ||
    record.manifestSha256 !== request.manifestSha256 ||
    record.ref !== request.ref ||
    !Number.isSafeInteger(record.acknowledgedOffset) ||
    Number(record.acknowledgedOffset) !== acknowledgedOffset
  ) {
    throw new Error('roand_migration_snapshot_chunk_result_invalid')
  }
  return {
    migrationId: request.migrationId,
    manifestSha256: request.manifestSha256,
    ref: request.ref,
    acknowledgedOffset
  }
}

export function parseRoandMigrationTerminalScrollbackSnapshots(
  value: unknown
): RoandMigrationTerminalScrollbackSnapshot[] {
  const snapshots = boundedArray(
    value,
    parseSnapshot,
    'scrollback_snapshots',
    MAX_ROAND_MIGRATION_SCROLLBACK_SNAPSHOTS
  )
  assertUnique(snapshots, (entry) => entry.ref, 'scrollback_snapshot_ref')
  assertUnique(snapshots, (entry) => `${entry.tabId}\0${entry.leafId}`, 'scrollback_snapshot_leaf')
  if (
    snapshots.reduce((total, entry) => total + entry.byteLength, 0) >
    MAX_ROAND_MIGRATION_SCROLLBACK_TOTAL_BYTES
  ) {
    throw new Error('roand_migration_dormant_scrollback_snapshots_too_large')
  }
  return snapshots
}

export function assertRoandMigrationScrollbackReferences(
  session: WorkspaceSessionState | undefined,
  snapshots: readonly RoandMigrationTerminalScrollbackSnapshot[]
): void {
  const expected = new Map(snapshots.map((entry) => [`${entry.tabId}\0${entry.leafId}`, entry]))
  let referenceCount = 0
  for (const [tabId, layout] of Object.entries(session?.terminalLayoutsByTabId ?? {})) {
    for (const [leafId, ref] of Object.entries(layout.scrollbackRefsByLeafId ?? {})) {
      const descriptor = expected.get(`${tabId}\0${leafId}`)
      if (!descriptor || descriptor.ref !== ref) {
        throw new Error('roand_migration_dormant_scrollback_reference_invalid')
      }
      referenceCount += 1
    }
  }
  if (referenceCount !== snapshots.length) {
    throw new Error('roand_migration_dormant_scrollback_reference_invalid')
  }
}

export function decodeRoandMigrationSnapshotChunk(bytesBase64: string): Buffer {
  return decodeRoandMigrationChunk(bytesBase64, 'roand_migration_snapshot_chunk_invalid')
}

/** One canonical, non-empty chunk of at most the shared transfer size; `error` names the channel. */
export function decodeRoandMigrationChunk(bytesBase64: string, error: string): Buffer {
  const bytes = Buffer.from(bytesBase64, 'base64')
  if (
    bytes.length === 0 ||
    bytes.length > ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES ||
    bytes.toString('base64') !== bytesBase64
  ) {
    throw new Error(error)
  }
  return bytes
}

function parseSnapshot(value: unknown): RoandMigrationTerminalScrollbackSnapshot {
  const record = requiredRecord(value, 'roand_migration_dormant_scrollback_snapshot_invalid')
  const ref = requiredString(record.ref, 'roand_migration_dormant_scrollback_ref_invalid')
  const sha256 = requiredString(record.sha256, 'roand_migration_dormant_scrollback_digest_invalid')
  if (
    !SnapshotRef.safeParse(ref).success ||
    !RoandMigrationDigestSchema.safeParse(sha256).success
  ) {
    throw new Error('roand_migration_dormant_scrollback_identity_invalid')
  }
  if (
    !Number.isSafeInteger(record.byteLength) ||
    Number(record.byteLength) < 1 ||
    Number(record.byteLength) > TERMINAL_SCROLLBACK_STORE_BYTE_LIMIT
  ) {
    throw new Error('roand_migration_dormant_scrollback_size_invalid')
  }
  return {
    tabId: requiredString(record.tabId, 'roand_migration_dormant_scrollback_tab_invalid'),
    leafId: requiredString(record.leafId, 'roand_migration_dormant_scrollback_leaf_invalid'),
    ref,
    sha256,
    byteLength: Number(record.byteLength)
  }
}
