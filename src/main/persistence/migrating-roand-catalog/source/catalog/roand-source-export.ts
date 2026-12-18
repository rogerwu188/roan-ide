// Export copies of relay-hosted SSH state without mutating source rows.
import {
  ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES,
  type RoandMigrationTerminalScrollbackSnapshot
} from '../../../../../shared/roand-migration/roand-migration-scrollback'
import type {
  RoandMigrationCatalogPayload,
  RoandMigrationDormantStatePayload,
  RoandMigrationManifest,
  RoandMigrationManifestSource
} from '../../../../../shared/roand-migration/roand-migration-manifest'
import { assertRoandMigrationManifestDigest } from '../../../../roand/migration/roand-migration-manifest-digest'
import type { StoreRuntimeState } from '../../../loading-store/store-runtime-state'
import {
  collectRoandMigrationUntransferredDependencyCensus,
  type RoandMigrationSourceDependencyCensus
} from '../sessions/roand-source-dependency-census'
import {
  collectRoandMigrationSourceDormantState,
  type RoandMigrationSourceDormantInspection
} from '../dormancy/roand-source-dormant-state'
import { readRoandMigrationSourceScrollbackChunk } from '../scrollback/roand-source-scrollback-state'
import {
  createRoandMigrationDeltaView,
  type RoandMigrationDeltaView
} from './roand-source-delta-view'
import { syncRoandMigrationScrollbackRetention } from '../scrollback/roand-source-scrollback-retention'
import { createRoandMigrationLeaveBehindView } from './roand-source-leave-behind-view'
import {
  collectRoandMigrationSourceDrafts,
  type RoandMigrationSourceDrafts
} from '../worktrees/roand-source-draft-rename'

type RoandSourceExportRuntime = Pick<
  StoreRuntimeState,
  'state' | 'terminalScrollbackSnapshotStorage' | 'retainedScrollbackRefsByMigrationId'
>

const roandSourceExportContext = Symbol('RoandSourceExportPersistence')

export class RoandSourceExportPersistence {
  readonly [roandSourceExportContext]: RoandSourceExportRuntime

  constructor(runtime: RoandSourceExportRuntime) {
    this[roandSourceExportContext] = runtime
  }

  collectRoandMigrationSourceDormantState(
    source: RoandMigrationManifestSource,
    catalog: RoandMigrationCatalogPayload,
    destinationEnvironmentId?: string
  ): RoandMigrationDormantStatePayload {
    const runtime = this[roandSourceExportContext]
    return collectRoandMigrationSourceDormantState(
      runtime.state,
      source,
      catalog,
      runtime.terminalScrollbackSnapshotStorage,
      destinationEnvironmentId
    ).payload
  }

  /** The export plus what it could not carry, for a move that must refuse rather than drop rows. */
  inspectRoandMigrationSourceDormantState(
    source: RoandMigrationManifestSource,
    catalog: RoandMigrationCatalogPayload,
    destinationEnvironmentId?: string,
    daemonHistoryLeaf?: (tabId: string, leafId: string) => boolean
  ): RoandMigrationSourceDormantInspection {
    const runtime = this[roandSourceExportContext]
    return collectRoandMigrationSourceDormantState(
      runtime.state,
      source,
      catalog,
      runtime.terminalScrollbackSnapshotStorage,
      destinationEnvironmentId,
      daemonHistoryLeaf
    )
  }

  collectRoandMigrationSourceDrafts(manifest: RoandMigrationManifest): RoandMigrationSourceDrafts {
    return collectRoandMigrationSourceDrafts(this[roandSourceExportContext].state, manifest)
  }

  createRoandMigrationDeltaView(moved: RoandMigrationManifest): RoandMigrationDeltaView {
    return createRoandMigrationDeltaView(this[roandSourceExportContext], moved)
  }

  /** Preview "Move anyway" without recording consent. */
  createRoandMigrationLeaveBehindView(targetId: string): RoandMigrationDeltaView {
    return createRoandMigrationLeaveBehindView(this[roandSourceExportContext], targetId)
  }

  inspectRoandMigrationUntransferredDependencies(
    manifest: RoandMigrationManifest
  ): RoandMigrationSourceDependencyCensus {
    const runtime = this[roandSourceExportContext]
    return collectRoandMigrationUntransferredDependencyCensus(
      runtime.state,
      manifest,
      runtime.terminalScrollbackSnapshotStorage
    )
  }

  /** Retain unfinished migrations' snapshots even if their tabs close. */
  syncRoandMigrationScrollbackRetention(pending: readonly RoandMigrationManifest[]): void {
    syncRoandMigrationScrollbackRetention(this[roandSourceExportContext], pending)
  }

  /** Verify snapshot bytes against the signed manifest so changed buffers cannot be transferred. */
  readRoandMigrationSourceSnapshotChunk(
    manifest: RoandMigrationManifest,
    ref: string,
    offset: number
  ): { bytesBase64: string; totalBytes: number; eof: boolean } {
    assertRoandMigrationManifestDigest(manifest)
    const descriptor: RoandMigrationTerminalScrollbackSnapshot | undefined =
      manifest.payload.dormantState?.terminalScrollbackSnapshots?.find((entry) => entry.ref === ref)
    if (!descriptor) {
      throw new Error('roand_migration_source_snapshot_unknown')
    }
    const runtime = this[roandSourceExportContext]
    return readRoandMigrationSourceScrollbackChunk({
      state: runtime.state,
      descriptor,
      retained: [...runtime.retainedScrollbackRefsByMigrationId.values()].some((refs) =>
        refs.has(ref)
      ),
      offset,
      length: ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES,
      storage: runtime.terminalScrollbackSnapshotStorage
    })
  }
}
