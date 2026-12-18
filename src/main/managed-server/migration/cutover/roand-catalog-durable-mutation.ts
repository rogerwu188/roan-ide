import type { RoandMigrationCatalogState } from '../../../../shared/roand-migration/roand-migration-manifest'

export async function resolveDurableRoandCatalogMutation(
  mutate: () => Promise<RoandMigrationCatalogState>,
  read: () => Promise<RoandMigrationCatalogState>,
  accepted: (state: RoandMigrationCatalogState) => boolean
) {
  try {
    return await mutate()
  } catch (mutationError) {
    let observed: RoandMigrationCatalogState
    try {
      observed = await read()
    } catch {
      throw mutationError
    }
    if (!accepted(observed)) {
      throw mutationError
    }
  }
  // State reads may reflect unflushed mutations; an idempotent acknowledgment proves durability.
  return mutate()
}
