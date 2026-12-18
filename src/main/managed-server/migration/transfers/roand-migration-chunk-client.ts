import { parseRoandMigrationSnapshotChunkResult } from '../../../../shared/roand-migration/roand-migration-scrollback'
import type {
  RoandMigrationSnapshotChunkRequest,
  RoandMigrationSnapshotChunkResult
} from '../../../../shared/roand-migration/roand-migration-scrollback'

import {
  findUnsupportedMigrationBlobKind,
  roandMigrationBlobKindUnsupportedBlocker,
  parseRoandMigrationBlobChunkResult
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'

import type {
  RoandMigrationBlobChunkRequest,
  RoandMigrationBlobChunkResult
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'

import { parsePairingCode } from '../../../../shared/remote-runtime/pairing/pairing'
import type { CatalogRequestOptions } from '../catalog/roand-migration-request'
import { sendSupportedMigrationRequest } from '../catalog/roand-migration-request'

export async function stageRemoteRoandMigrationSnapshotChunk(
  pairingCode: string,
  request: RoandMigrationSnapshotChunkRequest,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationSnapshotChunkResult> {
  const pairing = parsePairingCode(pairingCode)
  if (!pairing) {
    throw new Error('roand_migration_pairing_code_invalid')
  }
  const response = await sendSupportedMigrationRequest(
    pairing,
    'roand.migration.stageSnapshotChunk',
    request,
    options
  )
  if (!response.ok) {
    throw new Error(`roand_migration_snapshot_failed:${response.error.message}`)
  }
  return parseRoandMigrationSnapshotChunkResult(response.result, request)
}

export async function stageRemoteRoandMigrationBlobChunk(
  pairingCode: string,
  request: RoandMigrationBlobChunkRequest,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationBlobChunkResult> {
  const pairing = parsePairingCode(pairingCode)
  if (!pairing) {
    throw new Error('roand_migration_pairing_code_invalid')
  }
  const response = await sendSupportedMigrationRequest(
    pairing,
    'roand.migration.stageBlobChunk',
    request,
    options,
    false,
    null,
    // Recheck every request so a downgraded destination cannot stage an unsupported blob kind.
    (capabilities) => {
      const unsupported = findUnsupportedMigrationBlobKind([request.blob], capabilities)
      if (unsupported) {
        throw new Error(roandMigrationBlobKindUnsupportedBlocker(unsupported))
      }
    }
  )
  if (!response.ok) {
    throw new Error(`roand_migration_blob_failed:${response.error.message}`)
  }
  return parseRoandMigrationBlobChunkResult(response.result, request)
}
