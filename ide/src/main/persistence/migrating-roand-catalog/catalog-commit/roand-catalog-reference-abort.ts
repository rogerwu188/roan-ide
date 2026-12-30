import type {
  RoandMigrationCatalogAbortResult,
  RoandMigrationCatalogReference,
  RoandMigrationCatalogReferenceAbortResult,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'
import type { StoreRuntimeState } from '../../loading-store/store-runtime-state'

export function stagedManifests(state: StoreRuntimeState['state']): RoandMigrationManifest[] {
  return (state.roandMigrationStagedCatalogs ?? []).map((entry) => entry.manifest)
}

export function committedMigrations(
  state: StoreRuntimeState['state']
): { migrationId: string; manifestSha256: string }[] {
  return [
    ...(state.roandMigrationImportReceipts ?? []),
    ...(state.roandMigrationEvictedReceipts ?? [])
  ]
}

/** Use the stored manifest; an existing commit takes precedence over abort. */
export function abortRoandMigrationCatalogByReference(
  state: StoreRuntimeState['state'],
  reference: RoandMigrationCatalogReference,
  abortStaged: (manifest: RoandMigrationManifest) => RoandMigrationCatalogAbortResult
): RoandMigrationCatalogReferenceAbortResult {
  const identity = { migrationId: reference.migrationId, manifestSha256: reference.manifestSha256 }
  const committed = committedMigrations(state).find(
    (entry) => entry.migrationId === reference.migrationId
  )
  const staged = stagedManifests(state).find(
    (manifest) => manifest.migrationId === reference.migrationId
  )
  const held = committed ?? staged
  if (held && held.manifestSha256 !== reference.manifestSha256) {
    throw new Error('roand_migration_id_reused_with_different_manifest')
  }
  if (committed) {
    return { ...identity, state: 'committed', aborted: false }
  }
  if (!staged) {
    return { ...identity, state: 'absent', aborted: false }
  }
  const result = abortStaged(staged)
  return {
    ...identity,
    state: result.state === 'committed' ? 'committed' : 'absent',
    aborted: result.aborted
  }
}
