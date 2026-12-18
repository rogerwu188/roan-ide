import { parseRoandMigrationCatalogReferenceAbortResult } from '../../../../shared/roand-migration/roand-migration-catalog-state'
import type {
  RoandMigrationCatalogReference,
  RoandMigrationCatalogReferenceAbortResult
} from '../../../../shared/roand-migration/roand-migration-manifest'
import { ROAND_MIGRATION_CATALOG_ABORT_BY_REFERENCE_RUNTIME_CAPABILITY } from '../../../../shared/remote-runtime/protocol/roand-runtime-capabilities'
import { parsePairingCode } from '../../../../shared/remote-runtime/pairing/pairing'
import type { RuntimeRpcResponse } from '../../../../shared/remote-runtime/rpc/runtime-rpc-envelope'
import {
  ROAND_MIGRATION_DESTINATION_UNSUPPORTED,
  sendSupportedMigrationRequest,
  type CatalogRequestOptions
} from './roand-migration-request'

/** Unlike migration-unsupported, this refusal cannot prove no earlier stage exists. */
export const ROAND_MIGRATION_DESTINATION_ABORT_BY_REFERENCE_UNSUPPORTED =
  'roand_migration_destination_abort_by_reference_unsupported:Update ROAN IDE on this host to cancel this move.'

/** Abort by manifest identity when the full request cannot fit the sealed frame. */
export async function abortRemoteRoandMigrationCatalogByReference(
  pairingCode: string,
  manifest: RoandMigrationCatalogReference,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationCatalogReferenceAbortResult> {
  const pairing = parsePairingCode(pairingCode)
  if (!pairing) {
    throw new Error('roand_migration_pairing_code_invalid')
  }
  let supportsReference = false
  let response: RuntimeRpcResponse<unknown>
  try {
    response = await sendSupportedMigrationRequest(
      pairing,
      'roand.migration.abortCatalogByReference',
      { migrationId: manifest.migrationId, manifestSha256: manifest.manifestSha256 },
      options,
      false,
      null,
      (capabilities) => {
        supportsReference = capabilities.includes(
          ROAND_MIGRATION_CATALOG_ABORT_BY_REFERENCE_RUNTIME_CAPABILITY
        )
        if (!supportsReference) {
          throw new Error(ROAND_MIGRATION_DESTINATION_ABORT_BY_REFERENCE_UNSUPPORTED)
        }
      }
    )
  } catch (error) {
    // A missing method on a host that advertised it proves nothing about what it staged.
    if (
      supportsReference &&
      error instanceof Error &&
      error.message === ROAND_MIGRATION_DESTINATION_UNSUPPORTED
    ) {
      throw new Error(ROAND_MIGRATION_DESTINATION_ABORT_BY_REFERENCE_UNSUPPORTED)
    }
    throw error
  }
  if (!response.ok) {
    throw new Error(`roand_migration_abort_failed:${response.error.message}`)
  }
  return parseRoandMigrationCatalogReferenceAbortResult(response.result, manifest)
}
