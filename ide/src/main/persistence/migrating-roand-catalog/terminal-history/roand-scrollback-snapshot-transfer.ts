import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import type { RoandMigrationManifest } from '../../../../shared/roand-migration/roand-migration-manifest'
import {
  decodeRoandMigrationSnapshotChunk,
  type RoandMigrationSnapshotChunkRequest,
  type RoandMigrationSnapshotChunkResult,
  type RoandMigrationSnapshotUploadState,
  type RoandMigrationTerminalScrollbackSnapshot
} from '../../../../shared/roand-migration/roand-migration-scrollback'
import { syncDirectoryDurablySync } from '../../../filesystem/durable-file-write'
import {
  getTerminalScrollbackSnapshotPath,
  getTerminalScrollbackSnapshotRoot,
  type TerminalScrollbackSnapshotStorage
} from '../../../pty/scrollback/terminal-scrollback-snapshots'
import {
  appendRoandMigrationStagedChunk,
  ensureRoandMigrationDirectory,
  inspectRoandMigrationFinalFile,
  linkRoandMigrationStagedFile,
  roandMigrationFileMatches,
  roandMigrationStagedFileSize,
  roandMigrationStagingDirectory,
  pruneRoandMigrationStagingDirectories,
  removeRoandMigrationStagingDirectory,
  requireStagedRoandMigrationManifest
} from '../blob-transfer/roand-migration-staged-file'

/** Only the staged manifest's snapshots may receive chunks; retried ranges must match. */
export function stageRoandMigrationSnapshotChunk(args: {
  stagedManifest: RoandMigrationManifest | null
  storage: TerminalScrollbackSnapshotStorage
  request: RoandMigrationSnapshotChunkRequest
}): RoandMigrationSnapshotChunkResult {
  const manifest = requireStagedRoandMigrationManifest(
    args.stagedManifest,
    args.request,
    'roand_migration_snapshot_catalog_not_staged'
  )
  const descriptor = requireDescriptor(manifest, args.request.ref)
  const bytes = decodeRoandMigrationSnapshotChunk(args.request.bytesBase64)
  ensureRoandMigrationDirectory(stagingDirectory(args.storage, manifest))
  const acknowledgedOffset = appendRoandMigrationStagedChunk({
    channel: 'snapshot',
    path: stagedSnapshotPath(args.storage, manifest, descriptor),
    offset: args.request.offset,
    bytes,
    byteLength: descriptor.byteLength
  })
  return {
    migrationId: args.request.migrationId,
    manifestSha256: args.request.manifestSha256,
    ref: args.request.ref,
    acknowledgedOffset
  }
}

export function inspectRoandMigrationSnapshotUploads(
  manifest: RoandMigrationManifest,
  storage: TerminalScrollbackSnapshotStorage
): RoandMigrationSnapshotUploadState[] | undefined {
  const snapshots = manifest.payload.dormantState?.terminalScrollbackSnapshots ?? []
  if (snapshots.length === 0) {
    return undefined
  }
  return snapshots.map((descriptor) => ({
    ...descriptor,
    receivedBytes:
      inspectFinalSnapshot(storage, descriptor) === 'matching'
        ? descriptor.byteLength
        : roandMigrationStagedFileSize(
            stagedSnapshotPath(storage, manifest, descriptor),
            descriptor.byteLength
          )
  }))
}

export function assertRoandMigrationSnapshotsReady(
  manifest: RoandMigrationManifest,
  storage: TerminalScrollbackSnapshotStorage
): void {
  for (const upload of inspectRoandMigrationSnapshotUploads(manifest, storage) ?? []) {
    const finalStatus = inspectFinalSnapshot(storage, upload)
    if (finalStatus === 'conflict') {
      throw new Error(`roand_migration_snapshot_destination_conflict:${upload.ref}`)
    }
    if (upload.receivedBytes !== upload.byteLength) {
      throw new Error(`roand_migration_snapshot_incomplete:${upload.ref}`)
    }
    const path =
      finalStatus === 'matching'
        ? getTerminalScrollbackSnapshotPath(upload.ref, storage)
        : stagedSnapshotPath(storage, manifest, upload)
    if (!path || !roandMigrationFileMatches(path, upload)) {
      throw new Error(`roand_migration_snapshot_digest_mismatch:${upload.ref}`)
    }
  }
}

export function commitRoandMigrationSnapshots(
  manifest: RoandMigrationManifest,
  storage: TerminalScrollbackSnapshotStorage
): void {
  const snapshots = manifest.payload.dormantState?.terminalScrollbackSnapshots ?? []
  assertRoandMigrationSnapshotsReady(manifest, storage)
  const root = getTerminalScrollbackSnapshotRoot(storage)
  mkdirSync(root, { recursive: true, mode: 0o700 })
  for (const descriptor of snapshots) {
    const finalPath = getTerminalScrollbackSnapshotPath(descriptor.ref, storage)
    if (!finalPath) {
      throw new Error('roand_migration_snapshot_ref_invalid')
    }
    linkRoandMigrationStagedFile({
      stagedPath: stagedSnapshotPath(storage, manifest, descriptor),
      finalPath,
      expected: descriptor,
      conflictError: `roand_migration_snapshot_destination_conflict:${descriptor.ref}`
    })
  }
  syncDirectoryDurablySync(root)
  removeRoandMigrationStagingDirectory(root, manifest)
}

export function abortRoandMigrationSnapshots(
  manifest: RoandMigrationManifest,
  storage: TerminalScrollbackSnapshotStorage
): void {
  removeRoandMigrationStagingDirectory(getTerminalScrollbackSnapshotRoot(storage), manifest)
}

export function pruneRoandMigrationSnapshotStaging(
  stagedManifests: readonly RoandMigrationManifest[],
  storage: TerminalScrollbackSnapshotStorage
): void {
  pruneRoandMigrationStagingDirectories(getTerminalScrollbackSnapshotRoot(storage), stagedManifests)
}

function requireDescriptor(
  manifest: RoandMigrationManifest,
  ref: string
): RoandMigrationTerminalScrollbackSnapshot {
  const descriptor = manifest.payload.dormantState?.terminalScrollbackSnapshots?.find(
    (entry) => entry.ref === ref
  )
  if (!descriptor) {
    throw new Error('roand_migration_snapshot_unknown')
  }
  return descriptor
}

function inspectFinalSnapshot(
  storage: TerminalScrollbackSnapshotStorage,
  descriptor: RoandMigrationTerminalScrollbackSnapshot
): 'absent' | 'matching' | 'conflict' {
  return inspectRoandMigrationFinalFile(
    getTerminalScrollbackSnapshotPath(descriptor.ref, storage),
    descriptor
  )
}

function stagingDirectory(
  storage: TerminalScrollbackSnapshotStorage,
  manifest: RoandMigrationManifest
): string {
  return roandMigrationStagingDirectory(getTerminalScrollbackSnapshotRoot(storage), manifest)
}

function stagedSnapshotPath(
  storage: TerminalScrollbackSnapshotStorage,
  manifest: RoandMigrationManifest,
  descriptor: RoandMigrationTerminalScrollbackSnapshot
): string {
  return join(stagingDirectory(storage, manifest), `${descriptor.ref}.${descriptor.sha256}.part`)
}
