import type {
  RoandMigrationCatalogAbortResult,
  RoandMigrationCatalogReference,
  RoandMigrationCatalogReferenceAbortResult,
  RoandMigrationCatalogState,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'
import type {
  RoandMigrationSnapshotChunkRequest,
  RoandMigrationSnapshotChunkResult
} from '../../../../shared/roand-migration/roand-migration-scrollback'
import type {
  RoandMigrationBlobChunkRequest,
  RoandMigrationBlobChunkResult,
  RoandMigrationBlobDescriptor
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import {
  abortStagedRoandMigrationCatalogByReferenceDurably,
  abortStagedRoandMigrationCatalogDurably,
  commitStagedRoandMigrationCatalogDurably,
  getRoandMigrationCatalogState,
  stageRoandMigrationCatalogDurably
} from './roand-migration-catalog-import'
import { RoanRuntimeWithTerminalTurnStops } from '../../terminal/stop/terminal-turn-stop-request'
import type { RuntimeStore } from '../../construction/runtime-store-contract'

type MigrationStoreKey =
  | 'stageRoandMigrationCatalog'
  | 'commitStagedRoandMigrationCatalog'
  | 'stageRoandMigrationSnapshotChunk'
  | 'stageRoandMigrationBlobChunk'
  | 'abortStagedRoandMigrationCatalog'
  | 'abortStagedRoandMigrationCatalogByReference'
  | 'getRoandMigrationCatalogState'
  | 'flushPendingOrThrowAsync'

export abstract class RoanRuntimeWithMigrationCatalog extends RoanRuntimeWithTerminalTurnStops {
  async stageRoandMigrationCatalog(
    manifest: RoandMigrationManifest,
    options: { signal?: AbortSignal } = {}
  ): Promise<RoandMigrationCatalogState> {
    return stageRoandMigrationCatalogDurably({
      store: this.requireMigrationStore('stageRoandMigrationCatalog', 'flushPendingOrThrowAsync'),
      manifest,
      signal: options.signal
    })
  }

  async commitStagedRoandMigrationCatalog(
    manifest: RoandMigrationManifest,
    options: {
      signal?: AbortSignal
      expectedBlobs?: readonly RoandMigrationBlobDescriptor[]
    } = {}
  ): Promise<RoandMigrationCatalogState> {
    return commitStagedRoandMigrationCatalogDurably({
      store: this.requireMigrationStore(
        'commitStagedRoandMigrationCatalog',
        'flushPendingOrThrowAsync'
      ),
      manifest,
      signal: options.signal,
      expectedBlobs: options.expectedBlobs,
      worktreeHasLiveShells: this.migrationWorktreeHasLiveShells,
      onDurableCommit: () => {
        this.invalidateResolvedWorktreeCache()
        this.notifyReposChanged()
      }
    })
  }

  stageRoandMigrationSnapshotChunk(
    request: RoandMigrationSnapshotChunkRequest
  ): RoandMigrationSnapshotChunkResult {
    // SAFETY: The virtual Store may differ from the checked Store; preserve its native failure.
    return this.requireMigrationStore('stageRoandMigrationSnapshotChunk')
      .stageRoandMigrationSnapshotChunk!(request)
  }

  stageRoandMigrationBlobChunk(
    request: RoandMigrationBlobChunkRequest
  ): RoandMigrationBlobChunkResult {
    // SAFETY: The virtual Store may differ from the checked Store; preserve its native failure.
    return this.requireMigrationStore('stageRoandMigrationBlobChunk').stageRoandMigrationBlobChunk!(
      request
    )
  }

  async abortStagedRoandMigrationCatalog(
    manifest: RoandMigrationManifest,
    options: { signal?: AbortSignal } = {}
  ): Promise<RoandMigrationCatalogAbortResult> {
    return abortStagedRoandMigrationCatalogDurably({
      store: this.requireMigrationStore(
        'abortStagedRoandMigrationCatalog',
        'flushPendingOrThrowAsync'
      ),
      manifest,
      signal: options.signal
    })
  }

  async abortStagedRoandMigrationCatalogByReference(
    reference: RoandMigrationCatalogReference,
    options: { signal?: AbortSignal } = {}
  ): Promise<RoandMigrationCatalogReferenceAbortResult> {
    return abortStagedRoandMigrationCatalogByReferenceDurably({
      store: this.requireMigrationStore(
        'abortStagedRoandMigrationCatalogByReference',
        'flushPendingOrThrowAsync'
      ),
      reference,
      signal: options.signal
    })
  }

  getRoandMigrationCatalogState(manifest: RoandMigrationManifest): RoandMigrationCatalogState {
    return getRoandMigrationCatalogState({
      store: this.requireMigrationStore('getRoandMigrationCatalogState'),
      manifest,
      worktreeHasLiveShells: this.migrationWorktreeHasLiveShells
    })
  }

  /** Install deferred migrated history after host-shell discovery; unanswered inventory retries on the next catalog query. */
  async installPendingRoandMigrationShellHistory(): Promise<void> {
    const store = this.store
    // Every daemon start calls this; no pending blobs must cost no inventory.
    if (
      !store?.installPendingRoandMigrationReceivedBlobs ||
      !store.hasPendingRoandMigrationShellHistory?.()
    ) {
      return
    }
    // Inventory first to find restart-surviving shells; real worktrees preserve their restored orchestration receipts.
    if (
      this.ptyController?.listProcesses &&
      !(await this.refreshPtyWorktreeRecordsWithControllerInventory([
        ...(await this.getResolvedWorktreeMap()).values()
      ]))
    ) {
      console.warn('[roand-migration] shell history waits: the terminal inventory did not answer')
      return
    }
    store.installPendingRoandMigrationReceivedBlobs({
      worktreeHasLiveShells: this.migrationWorktreeHasLiveShells
    })
  }

  override onPtyExit(
    ...args: Parameters<RoanRuntimeWithTerminalTurnStops['onPtyExit']>
  ): ReturnType<RoanRuntimeWithTerminalTurnStops['onPtyExit']> {
    const worktreeId = this.ptysById.get(args[0])?.worktreeId
    const result = super.onPtyExit(...args)
    if (worktreeId) {
      try {
        this.store?.installDeferredRoandMigrationShellHistory?.(worktreeId, {
          worktreeHasLiveShells: this.migrationWorktreeHasLiveShells
        })
      } catch (error) {
        console.error('[roand-migration] installing deferred shell history failed:', error)
      }
    }
    return result
  }

  // Migrated history belongs here; same-id SSH twins never write it.
  private readonly migrationWorktreeHasLiveShells = (worktreeId: string): boolean =>
    this.getLivePtyIdsForWorktree(worktreeId, 'every', undefined, { resolvedConnectionId: null })
      .size > 0

  // Check the captured Store, not a potentially different virtual return.
  private requireMigrationStore(...methods: MigrationStoreKey[]): RuntimeStore {
    const store = this.store
    if (!store || methods.some((method) => typeof store[method] !== 'function')) {
      throw new Error('runtime_unavailable')
    }
    return this.requireStore()
  }
}
