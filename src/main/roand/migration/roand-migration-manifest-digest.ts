import { createHash } from 'node:crypto'
import {
  roandMigrationManifestHashInput,
  serializeRoandMigrationValue,
  type RoandMigrationManifest
} from '../../../shared/roand-migration/roand-migration-manifest'

export function computeRoandMigrationManifestSha256(
  manifest: Omit<RoandMigrationManifest, 'manifestSha256'>
): string {
  return createHash('sha256').update(roandMigrationManifestHashInput(manifest)).digest('hex')
}

/** Hash the received manifest: unknown fields from newer peers are part of its signature. */
export function assertRoandMigrationManifestDigest(manifest: unknown): void {
  if (typeof manifest !== 'object' || manifest === null || Array.isArray(manifest)) {
    throw new Error('roand_migration_manifest_invalid')
  }
  const unsigned = Object.fromEntries(
    Object.entries(manifest).filter(([key]) => key !== 'manifestSha256')
  )
  const digest = createHash('sha256').update(serializeRoandMigrationValue(unsigned)).digest('hex')
  if (!('manifestSha256' in manifest) || digest !== manifest.manifestSha256) {
    throw new Error('roand_migration_manifest_digest_mismatch')
  }
}
