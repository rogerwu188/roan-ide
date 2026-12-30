// Export only additions from older builds by subtracting prior migrations from a profile copy.
import type {
  RoandMigrationCatalogPayload,
  RoandMigrationDormantStatePayload,
  RoandMigrationManifest,
  RoandMigrationManifestSource
} from '../../../../../shared/roand-migration/roand-migration-manifest'
import type { FolderWorkspace } from '../../../../../shared/folder-workspaces/folder-workspace-types'
import type { ProjectGroup } from '../../../../../shared/project/groups/project-group-types'
import type { Repo } from '../../../../../shared/repository/repo-types'
import type { StoreRuntimeState } from '../../../loading-store/store-runtime-state'
import { subtractRoandSourceCatalogState } from './roand-source-catalog-subtraction'
import {
  collectRoandMigrationUntransferredDependencyCensus,
  type RoandMigrationSourceDependencyCensus
} from '../sessions/roand-source-dependency-census'
import { subtractRoandMigrationSourceDormantState } from '../dormancy/roand-source-dormant-subtraction'
import { collectRoandMigrationSourceDormantState } from '../dormancy/roand-source-dormant-state'
import { subtractRoandMigrationScopeWorkspaceSession } from '../sessions/roand-source-workspace-session-subtraction'

export type RoandMigrationDeltaView = {
  getRepos: () => Repo[]
  getFolderWorkspaces: () => FolderWorkspace[]
  getProjectGroups: () => ProjectGroup[]
  collectRoandMigrationSourceDormantState: (
    source: RoandMigrationManifestSource,
    catalog: RoandMigrationCatalogPayload,
    destinationEnvironmentId?: string
  ) => RoandMigrationDormantStatePayload
  inspectRoandMigrationUntransferredDependencies: (
    manifest: RoandMigrationManifest
  ) => RoandMigrationSourceDependencyCensus
}

/** moved includes today's edits to previously migrated rows. */
export function createRoandMigrationDeltaView(
  runtime: Pick<StoreRuntimeState, 'state' | 'terminalScrollbackSnapshotStorage'>,
  moved: RoandMigrationManifest
): RoandMigrationDeltaView {
  const state = structuredClone(runtime.state)
  subtractRoandSourceCatalogState(state, moved)
  subtractRoandMigrationSourceDormantState(state, moved)
  // The server owns the moved projects' tabs now, even ones the older build left unmovable.
  subtractRoandMigrationScopeWorkspaceSession(state, moved)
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
