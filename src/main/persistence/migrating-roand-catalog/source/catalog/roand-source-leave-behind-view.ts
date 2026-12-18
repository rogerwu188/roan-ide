// Offer "Move anyway" only when a consent-free preview shows it clears the blockers.
import type { StoreRuntimeState } from '../../../loading-store/store-runtime-state'
import { collectRoandMigrationUntransferredDependencyCensus } from '../sessions/roand-source-dependency-census'
import { collectRoandMigrationSourceDormantState } from '../dormancy/roand-source-dormant-state'
import type { RoandMigrationDeltaView } from './roand-source-delta-view'

export function createRoandMigrationLeaveBehindView(
  runtime: Pick<StoreRuntimeState, 'state' | 'terminalScrollbackSnapshotStorage'>,
  targetId: string
): RoandMigrationDeltaView {
  // Read-only collectors make a shallow copy sufficient.
  const state = {
    ...runtime.state,
    sshTargets: runtime.state.sshTargets.map((target) =>
      target.id === targetId
        ? { ...target, managedServerLeaveBehind: { confirmedAt: new Date(0).toISOString() } }
        : target
    )
  }
  const storage = runtime.terminalScrollbackSnapshotStorage
  return {
    getRepos: () => state.repos,
    getFolderWorkspaces: () => state.folderWorkspaces,
    getProjectGroups: () => state.projectGroups,
    collectRoandMigrationSourceDormantState: (source, catalog, destinationEnvironmentId) =>
      collectRoandMigrationSourceDormantState(
        state,
        source,
        catalog,
        storage,
        destinationEnvironmentId
      ).payload,
    inspectRoandMigrationUntransferredDependencies: (manifest) =>
      collectRoandMigrationUntransferredDependencyCensus(state, manifest, storage)
  }
}
