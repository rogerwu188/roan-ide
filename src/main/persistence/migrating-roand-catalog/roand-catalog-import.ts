import { MAX_ROAND_MIGRATION_STAGED_CATALOGS } from '../../../shared/roand-migration/roand-migration-staged-catalog-validation'
import { ROAND_CATALOG_COMMIT_DOMAINS } from './catalog-commit/roand-catalog-commit-domains'
import { ROAND_MIGRATION_MANIFEST_VERSION } from '../../../shared/roand-migration/roand-migration-manifest-validation'
import type {
  RoandMigrationCatalogAbortResult,
  RoandMigrationCatalogReference,
  RoandMigrationCatalogReferenceAbortResult,
  RoandMigrationCatalogState,
  RoandMigrationImportReceipt,
  RoandMigrationManifest
} from '../../../shared/roand-migration/roand-migration-manifest'
import type {
  RoandMigrationSnapshotChunkRequest,
  RoandMigrationSnapshotChunkResult
} from '../../../shared/roand-migration/roand-migration-scrollback'
import type {
  RoandMigrationBlobChunkRequest,
  RoandMigrationBlobChunkResult,
  RoandMigrationBlobDescriptor
} from '../../../shared/roand-migration/roand-migration-blob-transfer'
import type { RepoLifecycleOperations } from '../loading-store/project-catalog/repo-lifecycle-operations'
import type { StoreRuntimeState } from '../loading-store/store-runtime-state'

import { scheduleSave } from '../loading-store/profile-writing/write-scheduling'
import type { WriteSchedulingOperations } from '../loading-store/profile-writing/write-scheduling'
import {
  applyPreparedRoandMigrationCatalog,
  assertRoandMigrationReceiptMatchesManifest,
  assertSameRoandMigrationManifest,
  prepareRoandMigrationCatalog,
  type PreparedRoandMigrationCatalog
} from './catalog-commit/roand-catalog-records'
import {
  expireRoandMigrationStages,
  findRoandMigrationImportReceipt,
  isLiveRoandMigrationStage,
  recordRoandMigrationCommitWriteGeneration,
  recordRoandMigrationImportReceipt,
  type RoandMigrationCommitGenerationRuntime
} from './catalog-commit/roand-catalog-receipt-ledger'
import {
  abortRoandMigrationSnapshots,
  assertRoandMigrationSnapshotsReady,
  commitRoandMigrationSnapshots,
  inspectRoandMigrationSnapshotUploads,
  pruneRoandMigrationSnapshotStaging,
  stageRoandMigrationSnapshotChunk
} from './terminal-history/roand-scrollback-snapshot-transfer'
import {
  abortRoandMigrationBlobs,
  assertRoandMigrationBlobSetMatches,
  assertRoandMigrationBlobsReady,
  commitRoandMigrationBlobs,
  inspectRoandMigrationBlobUploads,
  pruneRoandMigrationBlobStaging,
  stageRoandMigrationBlobChunk
} from './blob-transfer/roand-migration-blob-staging'
import { withStagedAutomationRunHistory } from './catalog-commit/roand-staged-automation-run-history'
import { assertRoandMigrationBlobContentsValid } from './blob-transfer/roand-migration-blob-installers'
import {
  abortRoandMigrationCatalogByReference,
  committedMigrations,
  stagedManifests
} from './catalog-commit/roand-catalog-reference-abort'

type RoandCatalogImportRuntime = RoandMigrationCommitGenerationRuntime &
  Pick<StoreRuntimeState, 'state' | 'terminalScrollbackSnapshotStorage' | 'roandMigrationBlobRoot'>

const roandCatalogImportContext = Symbol('RoandCatalogImportPersistence')
type RoandCatalogImportContext = {
  runtime: RoandCatalogImportRuntime
  repos: RepoLifecycleOperations
  scheduling: WriteSchedulingOperations
}

// Manifests arrive parsed; the RPC boundary verified the digest over the bytes as sent.

export class RoandCatalogImportPersistence {
  readonly [roandCatalogImportContext]: RoandCatalogImportContext

  constructor(
    runtime: RoandCatalogImportRuntime,
    repos: RepoLifecycleOperations,
    scheduling: WriteSchedulingOperations
  ) {
    this[roandCatalogImportContext] = { runtime, repos, scheduling }
  }

  stageRoandMigrationCatalog(
    manifest: RoandMigrationManifest,
    options: { now?: () => Date } = {}
  ): RoandMigrationCatalogState {
    const context = this[roandCatalogImportContext]
    const now = options.now ?? (() => new Date())
    if (expireRoandMigrationStages(context.runtime.state, now().getTime())) {
      scheduleSave(context.scheduling, ['roandMigrationStagedCatalogs'])
    }
    pruneRoandMigrationSnapshotStaging(
      stagedManifests(context.runtime.state),
      context.runtime.terminalScrollbackSnapshotStorage
    )
    pruneRoandMigrationBlobStaging(
      stagedManifests(context.runtime.state),
      committedMigrations(context.runtime.state),
      context.runtime.roandMigrationBlobRoot
    )
    const current = migrationCatalogState(context.runtime, manifest)
    if (current.state === 'committed') {
      return current
    }
    prepareRoandMigrationCatalog(manifest, context.runtime.state)
    if (current.state === 'staged') {
      return current
    }
    const staged = context.runtime.state.roandMigrationStagedCatalogs ?? []
    if (staged.length >= MAX_ROAND_MIGRATION_STAGED_CATALOGS) {
      throw new Error('roand_migration_staging_capacity_exceeded')
    }
    const stagedAt = now().toISOString()
    context.runtime.state.roandMigrationStagedCatalogs = [
      ...staged,
      {
        version: ROAND_MIGRATION_MANIFEST_VERSION,
        manifest: structuredClone(manifest),
        stagedAt
      }
    ]
    scheduleSave(context.scheduling, ['roandMigrationStagedCatalogs'])
    return stagedCatalogState(manifest, stagedAt, context.runtime)
  }

  stageRoandMigrationSnapshotChunk(
    request: RoandMigrationSnapshotChunkRequest
  ): RoandMigrationSnapshotChunkResult {
    const context = this[roandCatalogImportContext]
    return stageRoandMigrationSnapshotChunk({
      stagedManifest:
        stagedManifests(context.runtime.state).find(
          (manifest) => manifest.migrationId === request.migrationId
        ) ?? null,
      storage: context.runtime.terminalScrollbackSnapshotStorage,
      request
    })
  }

  stageRoandMigrationBlobChunk(
    request: RoandMigrationBlobChunkRequest
  ): RoandMigrationBlobChunkResult {
    const context = this[roandCatalogImportContext]
    return stageRoandMigrationBlobChunk({
      stagedManifest:
        stagedManifests(context.runtime.state).find(
          (manifest) => manifest.migrationId === request.migrationId
        ) ?? null,
      root: context.runtime.roandMigrationBlobRoot,
      request
    })
  }

  /** Omitted expectedBlobs preserves older senders' commit behavior. */
  commitStagedRoandMigrationCatalog(
    manifest: RoandMigrationManifest,
    options: { now?: () => Date; expectedBlobs?: readonly RoandMigrationBlobDescriptor[] } = {}
  ): RoandMigrationCatalogState {
    const context = this[roandCatalogImportContext]
    const current = migrationCatalogState(context.runtime, manifest)
    if (current.state === 'committed') {
      return current
    }
    if (current.state !== 'staged') {
      throw new Error('roand_migration_catalog_not_staged')
    }
    const blobRoot = context.runtime.roandMigrationBlobRoot
    assertRoandMigrationSnapshotsReady(manifest, context.runtime.terminalScrollbackSnapshotStorage)
    if (options.expectedBlobs) {
      assertRoandMigrationBlobSetMatches(manifest, blobRoot, options.expectedBlobs)
    }
    assertRoandMigrationBlobsReady(manifest, blobRoot)
    assertRoandMigrationBlobContentsValid(manifest, blobRoot)
    const prepared = prepareRoandMigrationCatalog(
      withStagedAutomationRunHistory(manifest, blobRoot),
      context.runtime.state
    )
    commitRoandMigrationSnapshots(manifest, context.runtime.terminalScrollbackSnapshotStorage)
    commitRoandMigrationBlobs(manifest, blobRoot)
    const receipt = commitPreparedCatalog(context, manifest, prepared, options.now)
    const generationBefore = context.runtime.writeGeneration
    scheduleSave(context.scheduling, ROAND_CATALOG_COMMIT_DOMAINS)
    recordRoandMigrationCommitWriteGeneration(context.runtime, manifest, generationBefore)
    return committedCatalogState(receipt)
  }

  abortStagedRoandMigrationCatalog(
    manifest: RoandMigrationManifest
  ): RoandMigrationCatalogAbortResult {
    const context = this[roandCatalogImportContext]
    const current = migrationCatalogState(context.runtime, manifest)
    if (current.state === 'committed' || current.state === 'absent') {
      return { ...current, aborted: false }
    }
    // Staged rows are dormant and unreferenced outside this stage.
    context.runtime.state.roandMigrationStagedCatalogs = (
      context.runtime.state.roandMigrationStagedCatalogs ?? []
    ).filter((entry) => entry.manifest.migrationId !== manifest.migrationId)
    abortRoandMigrationSnapshots(manifest, context.runtime.terminalScrollbackSnapshotStorage)
    abortRoandMigrationBlobs(manifest, context.runtime.roandMigrationBlobRoot)
    scheduleSave(context.scheduling, ['roandMigrationStagedCatalogs'])
    return { ...absentCatalogState(manifest), aborted: true }
  }

  /** Use the stored manifest when the source cannot send one. */
  abortStagedRoandMigrationCatalogByReference(
    reference: RoandMigrationCatalogReference
  ): RoandMigrationCatalogReferenceAbortResult {
    return abortRoandMigrationCatalogByReference(
      this[roandCatalogImportContext].runtime.state,
      reference,
      (manifest) => this.abortStagedRoandMigrationCatalog(manifest)
    )
  }

  getRoandMigrationCatalogState(manifest: RoandMigrationManifest): RoandMigrationCatalogState {
    const context = this[roandCatalogImportContext]
    return migrationCatalogState(context.runtime, manifest)
  }

  hasStagedRoandMigrationCatalog(now: number = Date.now()): boolean {
    return (this[roandCatalogImportContext].runtime.state.roandMigrationStagedCatalogs ?? []).some(
      (entry) => isLiveRoandMigrationStage(entry.stagedAt, now)
    )
  }
}

function commitPreparedCatalog(
  context: RoandCatalogImportContext,
  manifest: RoandMigrationManifest,
  prepared: PreparedRoandMigrationCatalog,
  now?: () => Date
): RoandMigrationImportReceipt {
  applyPreparedRoandMigrationCatalog(prepared, context.runtime.state, context.repos)
  const receipt: RoandMigrationImportReceipt = {
    version: ROAND_MIGRATION_MANIFEST_VERSION,
    migrationId: manifest.migrationId,
    manifestSha256: manifest.manifestSha256,
    source: structuredClone(manifest.source),
    importedAt: (now ?? (() => new Date()))().toISOString(),
    repositoryIds: prepared.repositories.map((repo) => repo.id),
    projectGroupIds: prepared.projectGroups.map((group) => group.id),
    folderWorkspaceIds: prepared.folderWorkspaces.map((workspace) => workspace.id)
  }
  context.runtime.state.roandMigrationStagedCatalogs = (
    context.runtime.state.roandMigrationStagedCatalogs ?? []
  ).filter((entry) => entry.manifest.migrationId !== manifest.migrationId)
  recordRoandMigrationImportReceipt(context.runtime.state, receipt)
  return receipt
}

function migrationCatalogState(
  runtime: RoandCatalogImportRuntime,
  manifest: RoandMigrationManifest
): RoandMigrationCatalogState {
  const { state } = runtime
  const receipt = findRoandMigrationImportReceipt(state, manifest)
  if (receipt) {
    assertCommittedReceipt(receipt, manifest)
    return committedCatalogState(receipt)
  }
  const staged = state.roandMigrationStagedCatalogs?.find(
    (entry) => entry.manifest.migrationId === manifest.migrationId
  )
  if (!staged) {
    return absentCatalogState(manifest)
  }
  assertSameRoandMigrationManifest(staged.manifest, manifest)
  return stagedCatalogState(manifest, staged.stagedAt, runtime)
}

// A committed receipt stays authoritative even after live rows and snapshots change.
function assertCommittedReceipt(
  receipt: RoandMigrationImportReceipt,
  manifest: RoandMigrationManifest
): void {
  if (receipt.manifestSha256 !== manifest.manifestSha256) {
    throw new Error('roand_migration_id_reused_with_different_manifest')
  }
  assertRoandMigrationReceiptMatchesManifest(receipt, manifest)
}

function absentCatalogState(manifest: RoandMigrationManifest): RoandMigrationCatalogState {
  return {
    state: 'absent',
    migrationId: manifest.migrationId,
    manifestSha256: manifest.manifestSha256
  }
}

function stagedCatalogState(
  manifest: RoandMigrationManifest,
  stagedAt: string,
  runtime: RoandCatalogImportRuntime
): RoandMigrationCatalogState {
  const snapshotUploads = inspectRoandMigrationSnapshotUploads(
    manifest,
    runtime.terminalScrollbackSnapshotStorage
  )
  // Omit absent uploads to preserve older hosts' response shape.
  const blobUploads = inspectRoandMigrationBlobUploads(manifest, runtime.roandMigrationBlobRoot)
  return {
    state: 'staged',
    migrationId: manifest.migrationId,
    manifestSha256: manifest.manifestSha256,
    stagedAt,
    ...(snapshotUploads ? { snapshotUploads } : {}),
    ...(blobUploads ? { blobUploads } : {})
  }
}

function committedCatalogState(receipt: RoandMigrationImportReceipt): RoandMigrationCatalogState {
  return {
    state: 'committed',
    migrationId: receipt.migrationId,
    manifestSha256: receipt.manifestSha256,
    receipt: structuredClone(receipt)
  }
}
