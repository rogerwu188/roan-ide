// The manifest omits blobs; descriptor filenames make staged uploads resumable after restart.
import { readFileSync, readdirSync, rmSync } from 'node:fs'
import { dirname, join } from 'node:path'
import {
  ROAND_MIGRATION_BLOB_KINDS,
  assertRoandMigrationBlobSet,
  decodeRoandMigrationBlobChunk,
  roandMigrationBlobIdentity,
  parseRoandMigrationBlobDescriptor,
  sameRoandMigrationBlob,
  type RoandMigrationBlobChunkRequest,
  type RoandMigrationBlobChunkResult,
  type RoandMigrationBlobDescriptor,
  type RoandMigrationBlobKind,
  type RoandMigrationBlobUploadState
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import type { RoandMigrationManifest } from '../../../../shared/roand-migration/roand-migration-manifest'
import { syncDirectoryDurablySync } from '../../../filesystem/durable-file-write'
import {
  appendRoandMigrationStagedChunk,
  ensureRoandMigrationDirectory,
  inspectRoandMigrationFinalFile,
  linkRoandMigrationStagedFile,
  roandMigrationFileMatches,
  roandMigrationStagedFileSize,
  roandMigrationStagingDirectory,
  roandMigrationStagingKey,
  pruneRoandMigrationKeyedDirectories,
  pruneRoandMigrationStagingDirectories,
  removeRoandMigrationStagingDirectory,
  requireStagedRoandMigrationManifest,
  type RoandMigrationRequestIdentity
} from './roand-migration-staged-file'

const RECEIVED_DIRECTORY = 'received'
const STAGED_BLOB_NAME = /^([^.]+)\.([a-f0-9]{64})\.([1-9][0-9]*)\.part$/

type RoandMigrationBlobName = Pick<RoandMigrationBlobDescriptor, 'blobKind' | 'key'>

type ReceivedBlobPathResolver = (
  root: string,
  manifest: RoandMigrationRequestIdentity,
  descriptor: RoandMigrationBlobName
) => string

const receivedDirectoryPath: ReceivedBlobPathResolver = (root, manifest, descriptor) =>
  join(receivedBlobsDirectory(root, manifest), descriptor.blobKind, descriptor.key)

const RECEIVED_BLOB_DESTINATIONS: Record<RoandMigrationBlobKind, ReceivedBlobPathResolver> = {
  'terminal-restore-hints': receivedDirectoryPath,
  'shell-history': receivedDirectoryPath,
  'agent-session-records': receivedDirectoryPath,
  'terminal-history': receivedDirectoryPath,
  'automation-run-history': receivedDirectoryPath
}

export function getRoandMigrationReceivedBlobPath(
  root: string,
  manifest: RoandMigrationRequestIdentity,
  descriptor: RoandMigrationBlobName
): string {
  return RECEIVED_BLOB_DESTINATIONS[descriptor.blobKind](root, manifest, descriptor)
}

export function listRoandMigrationReceivedBlobNames(
  root: string,
  manifest: RoandMigrationRequestIdentity,
  blobKind: RoandMigrationBlobKind
): string[] {
  return readDirectory(join(receivedBlobsDirectory(root, manifest), blobKind))
}

export type RoandMigrationBlobChunkStaging = {
  stagedManifest: RoandMigrationManifest | null
  root: string
  request: RoandMigrationBlobChunkRequest
}

export function stageRoandMigrationBlobChunk(
  args: RoandMigrationBlobChunkStaging
): RoandMigrationBlobChunkResult {
  const manifest = requireStagedRoandMigrationManifest(
    args.stagedManifest,
    args.request,
    'roand_migration_blob_catalog_not_staged'
  )
  const descriptor = parseRoandMigrationBlobDescriptor(args.request.blob)
  const bytes = decodeRoandMigrationBlobChunk(args.request.bytesBase64)
  const staged = stagedBlobDescriptors(args.root, manifest)
  const existing = staged.find(
    (entry) => roandMigrationBlobIdentity(entry) === roandMigrationBlobIdentity(descriptor)
  )
  if (existing && !sameRoandMigrationBlob(existing, descriptor)) {
    // Replacing staged bytes requires abort and restage.
    throw new Error(`roand_migration_blob_descriptor_conflict:${descriptor.blobKind}`)
  }
  if (!existing) {
    assertRoandMigrationBlobSet([...staged, descriptor])
  }
  const path = stagedBlobPath(args.root, manifest, descriptor)
  ensureRoandMigrationDirectory(dirname(path))
  const receivedBytes = appendRoandMigrationStagedChunk({
    channel: 'blob',
    path,
    offset: args.request.offset,
    bytes,
    byteLength: descriptor.byteLength
  })
  return {
    migrationId: args.request.migrationId,
    manifestSha256: args.request.manifestSha256,
    blobKind: descriptor.blobKind,
    key: descriptor.key,
    receivedBytes
  }
}

export function inspectRoandMigrationBlobUploads(
  manifest: RoandMigrationManifest,
  root: string
): RoandMigrationBlobUploadState[] | undefined {
  const uploads = stagedBlobDescriptors(root, manifest).map((descriptor) => ({
    ...descriptor,
    receivedBytes:
      inspectReceivedBlob(root, manifest, descriptor) === 'matching'
        ? descriptor.byteLength
        : roandMigrationStagedFileSize(
            stagedBlobPath(root, manifest, descriptor),
            descriptor.byteLength
          )
  }))
  return uploads.length > 0 ? uploads : undefined
}

export function assertRoandMigrationBlobsReady(
  manifest: RoandMigrationManifest,
  root: string
): void {
  for (const upload of inspectRoandMigrationBlobUploads(manifest, root) ?? []) {
    const label = `${upload.blobKind}:${upload.key}`
    const finalStatus = inspectReceivedBlob(root, manifest, upload)
    if (finalStatus === 'conflict') {
      throw new Error(`roand_migration_blob_destination_conflict:${label}`)
    }
    if (upload.receivedBytes !== upload.byteLength) {
      throw new Error(`roand_migration_blob_incomplete:${label}`)
    }
    if (
      finalStatus !== 'matching' &&
      !roandMigrationFileMatches(stagedBlobPath(root, manifest, upload), upload)
    ) {
      throw new Error(`roand_migration_blob_digest_mismatch:${label}`)
    }
  }
}

/** Verified staged files; call after assertRoandMigrationBlobsReady in the same synchronous turn. */
export function stagedRoandMigrationBlobFiles(
  manifest: RoandMigrationManifest,
  root: string
): { descriptor: RoandMigrationBlobDescriptor; path: string }[] {
  return stagedBlobDescriptors(root, manifest).map((descriptor) => ({
    descriptor,
    path: stagedBlobPath(root, manifest, descriptor)
  }))
}

/** A blob's verified bytes, staged or already moved to received by an earlier commit attempt. */
export function readRoandMigrationBlob(
  manifest: RoandMigrationManifest,
  root: string,
  descriptor: RoandMigrationBlobDescriptor
): Buffer {
  for (const path of [
    stagedBlobPath(root, manifest, descriptor),
    getRoandMigrationReceivedBlobPath(root, manifest, descriptor)
  ]) {
    if (roandMigrationFileMatches(path, descriptor)) {
      return readFileSync(path)
    }
  }
  throw new Error(`roand_migration_blob_incomplete:${descriptor.blobKind}:${descriptor.key}`)
}

/** Reject missing or extra blobs, including leftovers from another capture. */
export function assertRoandMigrationBlobSetMatches(
  manifest: RoandMigrationManifest,
  root: string,
  expected: readonly RoandMigrationBlobDescriptor[]
): void {
  assertRoandMigrationBlobSet(expected)
  const wanted = new Map(expected.map((entry) => [roandMigrationBlobIdentity(entry), entry]))
  const staged = stagedBlobDescriptors(root, manifest)
  const stagedIds = new Set(staged.map(roandMigrationBlobIdentity))
  for (const descriptor of staged) {
    const match = wanted.get(roandMigrationBlobIdentity(descriptor))
    if (!match || !sameRoandMigrationBlob(match, descriptor)) {
      throw blobSetMismatch(descriptor)
    }
  }
  for (const identity of receivedBlobIdentities(root, manifest)) {
    if (!wanted.has(identity)) {
      throw new Error('roand_migration_blob_set_mismatch')
    }
  }
  for (const descriptor of expected) {
    // Previous commit attempts may have moved these bytes to received.
    if (
      !stagedIds.has(roandMigrationBlobIdentity(descriptor)) &&
      inspectReceivedBlob(root, manifest, descriptor) !== 'matching'
    ) {
      throw blobSetMismatch(descriptor)
    }
  }
}

/** Call assertRoandMigrationBlobsReady in the same synchronous turn so no chunk can change verified bytes. */
export function commitRoandMigrationBlobs(manifest: RoandMigrationManifest, root: string): void {
  const directories = new Set<string>()
  for (const descriptor of stagedBlobDescriptors(root, manifest)) {
    const finalPath = getRoandMigrationReceivedBlobPath(root, manifest, descriptor)
    ensureRoandMigrationDirectory(dirname(finalPath))
    linkRoandMigrationStagedFile({
      stagedPath: stagedBlobPath(root, manifest, descriptor),
      finalPath,
      expected: descriptor,
      conflictError: `roand_migration_blob_destination_conflict:${descriptor.blobKind}:${descriptor.key}`
    })
    directories.add(dirname(finalPath))
  }
  for (const directory of directories) {
    syncDirectoryDurablySync(directory)
  }
  removeRoandMigrationStagingDirectory(root, manifest)
}

/** Also remove blobs moved by a commit that never landed. */
export function abortRoandMigrationBlobs(manifest: RoandMigrationManifest, root: string): void {
  removeRoandMigrationStagingDirectory(root, manifest)
  rmSync(receivedBlobsDirectory(root, manifest), { recursive: true, force: true })
}

export function pruneRoandMigrationBlobStaging(
  stagedManifests: readonly RoandMigrationManifest[],
  committedMigrations: readonly RoandMigrationRequestIdentity[],
  root: string
): void {
  pruneRoandMigrationStagingDirectories(root, stagedManifests)
  pruneRoandMigrationKeyedDirectories(join(root, RECEIVED_DIRECTORY), [
    ...stagedManifests,
    ...committedMigrations
  ])
}

function blobSetMismatch(descriptor: RoandMigrationBlobDescriptor): Error {
  return new Error(`roand_migration_blob_set_mismatch:${descriptor.blobKind}:${descriptor.key}`)
}

function receivedBlobIdentities(root: string, manifest: RoandMigrationManifest): string[] {
  const received = receivedBlobsDirectory(root, manifest)
  return ROAND_MIGRATION_BLOB_KINDS.flatMap((blobKind) =>
    readDirectory(join(received, blobKind)).map((key) =>
      roandMigrationBlobIdentity({ blobKind, key })
    )
  )
}

function stagedBlobDescriptors(
  root: string,
  manifest: RoandMigrationManifest
): RoandMigrationBlobDescriptor[] {
  const staging = roandMigrationStagingDirectory(root, manifest)
  const descriptors: RoandMigrationBlobDescriptor[] = []
  for (const blobKind of ROAND_MIGRATION_BLOB_KINDS) {
    for (const name of readDirectory(join(staging, blobKind))) {
      const match = STAGED_BLOB_NAME.exec(name)
      if (!match) {
        continue
      }
      try {
        descriptors.push(
          parseRoandMigrationBlobDescriptor({
            blobKind,
            key: match[1],
            sha256: match[2],
            byteLength: Number(match[3])
          })
        )
      } catch {
        // Foreign names cannot belong to the staged set.
      }
    }
  }
  return descriptors
}

function readDirectory(path: string): string[] {
  try {
    return readdirSync(path).sort()
  } catch {
    return []
  }
}

function inspectReceivedBlob(
  root: string,
  manifest: RoandMigrationManifest,
  descriptor: RoandMigrationBlobDescriptor
): 'absent' | 'matching' | 'conflict' {
  return inspectRoandMigrationFinalFile(
    getRoandMigrationReceivedBlobPath(root, manifest, descriptor),
    descriptor
  )
}

function receivedBlobsDirectory(root: string, manifest: RoandMigrationRequestIdentity): string {
  return join(root, RECEIVED_DIRECTORY, roandMigrationStagingKey(manifest))
}

function stagedBlobPath(
  root: string,
  manifest: RoandMigrationManifest,
  descriptor: RoandMigrationBlobDescriptor
): string {
  return join(
    roandMigrationStagingDirectory(root, manifest),
    descriptor.blobKind,
    `${descriptor.key}.${descriptor.sha256}.${descriptor.byteLength}.part`
  )
}
