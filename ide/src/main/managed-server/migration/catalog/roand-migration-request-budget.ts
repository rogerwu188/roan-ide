import type { RoandMigrationManifest } from '../../../../shared/roand-migration/roand-migration-manifest'
import {
  REMOTE_RUNTIME_MAX_INBOUND_REQUEST_JSON_BYTES,
  REMOTE_RUNTIME_REQUEST_ENVELOPE_RESERVE_BYTES
} from '../../../../shared/remote-runtime/remote-runtime-memory-limits'
import { describeOversizedRoandMigrationPayload } from './roand-migration-payload-capacity'

/** The largest catalog-request params that still fit the host's sealed inbound frame. */
export const ROAND_MIGRATION_REQUEST_PARAMS_BUDGET_BYTES =
  REMOTE_RUNTIME_MAX_INBOUND_REQUEST_JSON_BYTES - REMOTE_RUNTIME_REQUEST_ENVELOPE_RESERVE_BYTES

/** Reject oversized manifest requests before fencing: stage/state/full abort would all exceed the sealed frame and close its socket. */
export function assertRoandMigrationRequestFits(params: {
  manifest: RoandMigrationManifest
}): void {
  if (!roandMigrationRequestFits(params)) {
    throw new Error(
      describeOversizedRoandMigrationPayload(
        params.manifest.payload,
        ROAND_MIGRATION_REQUEST_PARAMS_BUDGET_BYTES
      )
    )
  }
}

export function roandMigrationRequestFits(params: { manifest: RoandMigrationManifest }): boolean {
  return (
    Buffer.byteLength(JSON.stringify(params), 'utf8') <= ROAND_MIGRATION_REQUEST_PARAMS_BUDGET_BYTES
  )
}
