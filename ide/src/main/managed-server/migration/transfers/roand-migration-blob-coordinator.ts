/** Check every blob kind against destination capabilities before uploading. Resume from staged offsets and confirm lost acknowledgements by re-reading state; never assume delivery or silently omit unsupported data. */
import {
  ROAND_MIGRATION_BLOB_CHUNK_BYTES,
  type RoandMigrationBlobChunkRequest,
  type RoandMigrationBlobChunkResult,
  type RoandMigrationBlobDescriptor,
  assertRoandMigrationBlobSet,
  findUnsupportedMigrationBlobKind,
  roandMigrationBlobIdentity,
  roandMigrationBlobKindUnsupportedBlocker,
  sameRoandMigrationBlob
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import type {
  RoandMigrationCatalogState,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'

export type RoandMigrationBlobSource = {
  /** Return the descriptor's exact hashed bytes at offset, up to maxBytes. */
  readChunk: (
    descriptor: RoandMigrationBlobDescriptor,
    offset: number,
    maxBytes: number
  ) => Promise<Buffer>
}

export type RoandMigrationBlobDestination = {
  readCapabilities: () => Promise<readonly string[]>
  readState: (manifest: RoandMigrationManifest) => Promise<RoandMigrationCatalogState>
  stageChunk: (request: RoandMigrationBlobChunkRequest) => Promise<RoandMigrationBlobChunkResult>
}

/** Serve exported bytes, refusing any descriptor they were not exported as. */
export function exportedRoandMigrationBlobSource(
  blobs: readonly { descriptor: RoandMigrationBlobDescriptor; bytes: Buffer }[]
): RoandMigrationBlobSource {
  return {
    readChunk: async (descriptor, offset, maxBytes) => {
      const blob = blobs.find((entry) => sameRoandMigrationBlob(entry.descriptor, descriptor))
      if (!blob) {
        throw new Error(`roand_migration_source_blob_changed:${descriptor.blobKind}`)
      }
      return blob.bytes.subarray(offset, offset + maxBytes)
    }
  }
}

type RoandMigrationBlobTransfer = {
  source: RoandMigrationBlobSource
  manifest: RoandMigrationManifest
  blobs: readonly RoandMigrationBlobDescriptor[]
  destination: RoandMigrationBlobDestination
}

type StagedCatalogState = Extract<RoandMigrationCatalogState, { state: 'staged' }>

export async function transferRoandMigrationBlobs(
  transfer: RoandMigrationBlobTransfer
): Promise<void> {
  if (transfer.blobs.length === 0) {
    return
  }
  assertRoandMigrationBlobSet(transfer.blobs)
  const unsupported = findUnsupportedMigrationBlobKind(
    transfer.blobs,
    await transfer.destination.readCapabilities()
  )
  if (unsupported) {
    throw new Error(roandMigrationBlobKindUnsupportedBlocker(unsupported))
  }
  const offsets = receivedOffsets(transfer, await readStagedState(transfer))
  for (const blob of transfer.blobs) {
    let offset = offsets.get(roandMigrationBlobIdentity(blob)) ?? 0
    while (offset < blob.byteLength) {
      const bytes = await transfer.source.readChunk(
        blob,
        offset,
        Math.min(ROAND_MIGRATION_BLOB_CHUNK_BYTES, blob.byteLength - offset)
      )
      if (
        bytes.length === 0 ||
        bytes.length > ROAND_MIGRATION_BLOB_CHUNK_BYTES ||
        offset + bytes.length > blob.byteLength
      ) {
        throw new Error(`roand_migration_source_blob_changed:${blob.blobKind}`)
      }
      const request: RoandMigrationBlobChunkRequest = {
        migrationId: transfer.manifest.migrationId,
        manifestSha256: transfer.manifest.manifestSha256,
        blob: { ...blob },
        offset,
        bytesBase64: bytes.toString('base64')
      }
      offset = await stageChunkWithRecovery(transfer, request, offset + bytes.length)
    }
  }
  assertAllReceived(transfer, await readStagedState(transfer))
}

async function readStagedState(transfer: RoandMigrationBlobTransfer): Promise<StagedCatalogState> {
  const state = await transfer.destination.readState(transfer.manifest)
  if (state.state !== 'staged') {
    throw new Error('roand_migration_blob_catalog_not_staged')
  }
  return state
}

function receivedOffsets(
  transfer: RoandMigrationBlobTransfer,
  state: StagedCatalogState
): Map<string, number> {
  const wanted = new Map(transfer.blobs.map((blob) => [roandMigrationBlobIdentity(blob), blob]))
  const offsets = new Map<string, number>()
  for (const upload of state.blobUploads ?? []) {
    const blob = wanted.get(roandMigrationBlobIdentity(upload))
    // A reused key with different bytes is another capture; restaging would mix them.
    if (!blob || !sameRoandMigrationBlob(blob, upload)) {
      throw new Error(`roand_migration_blob_descriptor_conflict:${upload.blobKind}`)
    }
    offsets.set(roandMigrationBlobIdentity(upload), upload.receivedBytes)
  }
  return offsets
}

function assertAllReceived(transfer: RoandMigrationBlobTransfer, state: StagedCatalogState): void {
  const received = receivedOffsets(transfer, state)
  for (const blob of transfer.blobs) {
    if (received.get(roandMigrationBlobIdentity(blob)) !== blob.byteLength) {
      throw new Error(`roand_migration_blob_transfer_incomplete:${blob.blobKind}`)
    }
  }
}

async function stageChunkWithRecovery(
  transfer: RoandMigrationBlobTransfer,
  request: RoandMigrationBlobChunkRequest,
  expectedOffset: number
): Promise<number> {
  try {
    const result = await transfer.destination.stageChunk(request)
    if (result.receivedBytes !== expectedOffset) {
      throw new Error('roand_migration_blob_ack_invalid')
    }
    return result.receivedBytes
  } catch (error) {
    try {
      const observed = await transfer.destination.readState(transfer.manifest)
      const received =
        observed.state === 'staged'
          ? observed.blobUploads?.find(
              (entry) =>
                roandMigrationBlobIdentity(entry) === roandMigrationBlobIdentity(request.blob)
            )?.receivedBytes
          : undefined
      if (received === expectedOffset) {
        return received
      }
    } catch {
      // Unverifiable chunks retain the original failure.
    }
    throw error
  }
}
