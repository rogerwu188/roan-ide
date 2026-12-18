import type {
  RoandMigrationCatalogAbortResult,
  RoandMigrationCatalogReference,
  RoandMigrationCatalogReferenceAbortResult,
  RoandMigrationCatalogState,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'
import type { RoandMigrationBlobDescriptor } from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import type { Store } from '../../../persistence/loading-store/store'

/** A moved history waits while a shell runs in its worktree: that shell would overwrite it. */
type WorktreeHasLiveShells = (worktreeId: string) => boolean

type RoandMigrationCatalogFlushStore = Partial<Pick<Store, 'flushPendingOrThrowAsync'>>
type RoandMigrationCatalogStageStore = RoandMigrationCatalogFlushStore &
  Partial<Pick<Store, 'stageRoandMigrationCatalog'>>
type RoandMigrationCatalogCommitStore = RoandMigrationCatalogFlushStore &
  Partial<Pick<Store, 'commitStagedRoandMigrationCatalog' | 'installRoandMigrationReceivedBlobs'>>
type RoandMigrationCatalogAbortStore = RoandMigrationCatalogFlushStore &
  Partial<Pick<Store, 'abortStagedRoandMigrationCatalog'>>
type RoandMigrationCatalogAbortByReferenceStore = RoandMigrationCatalogFlushStore &
  Partial<Pick<Store, 'abortStagedRoandMigrationCatalogByReference'>>

export async function stageRoandMigrationCatalogDurably(args: {
  store: RoandMigrationCatalogStageStore
  manifest: RoandMigrationManifest
  signal?: AbortSignal
}): Promise<RoandMigrationCatalogState> {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  const result = args.store.stageRoandMigrationCatalog!(args.manifest)
  await flushMigrationState(args.store, args.signal)
  return result
}

export async function commitStagedRoandMigrationCatalogDurably(args: {
  store: RoandMigrationCatalogCommitStore
  manifest: RoandMigrationManifest
  signal?: AbortSignal
  expectedBlobs?: readonly RoandMigrationBlobDescriptor[]
  onDurableCommit: () => void
  worktreeHasLiveShells?: WorktreeHasLiveShells
}): Promise<RoandMigrationCatalogState> {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  const result = args.store.commitStagedRoandMigrationCatalog!(
    args.manifest,
    args.expectedBlobs ? { expectedBlobs: args.expectedBlobs } : {}
  )
  await flushMigrationState(args.store, args.signal)
  args.onDurableCommit()
  installReceivedBlobs(args.store, args.manifest, args.worktreeHasLiveShells)
  return result
}

/** After the durable commit, on its retries and state queries; the store load retries too. */
function installReceivedBlobs(
  store: Partial<Pick<Store, 'installRoandMigrationReceivedBlobs'>>,
  manifest: RoandMigrationManifest,
  worktreeHasLiveShells: WorktreeHasLiveShells | undefined
): void {
  try {
    store.installRoandMigrationReceivedBlobs?.(manifest, { worktreeHasLiveShells })
  } catch (error) {
    // The catalog is committed; a failed install keeps its blob for the next retry.
    console.error('[roand-migration] installing received blobs failed:', error)
  }
}

export async function abortStagedRoandMigrationCatalogDurably(args: {
  store: RoandMigrationCatalogAbortStore
  manifest: RoandMigrationManifest
  signal?: AbortSignal
}): Promise<RoandMigrationCatalogAbortResult> {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  const result = args.store.abortStagedRoandMigrationCatalog!(args.manifest)
  // An already-absent retry may follow an in-memory abort whose flush failed.
  if (result.state === 'absent') {
    await flushMigrationState(args.store, args.signal)
    return { ...result, durableAbsent: true }
  }
  return result
}

export async function abortStagedRoandMigrationCatalogByReferenceDurably(args: {
  store: RoandMigrationCatalogAbortByReferenceStore
  reference: RoandMigrationCatalogReference
  signal?: AbortSignal
}): Promise<RoandMigrationCatalogReferenceAbortResult> {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  const result = args.store.abortStagedRoandMigrationCatalogByReference!(args.reference)
  await flushMigrationState(args.store, args.signal)
  // Either answer is flushed first, so a source that cannot re-send the manifest may act on it.
  return result.state === 'absent'
    ? { ...result, durableAbsent: true }
    : { ...result, durableCommitted: true }
}

export function getRoandMigrationCatalogState(args: {
  store: Partial<
    Pick<Store, 'getRoandMigrationCatalogState' | 'installRoandMigrationReceivedBlobs'>
  >
  manifest: RoandMigrationManifest
  worktreeHasLiveShells?: WorktreeHasLiveShells
}): RoandMigrationCatalogState {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  const result = args.store.getRoandMigrationCatalogState!(args.manifest)
  if (result.state === 'committed') {
    installReceivedBlobs(args.store, args.manifest, args.worktreeHasLiveShells)
  }
  return result
}

function flushMigrationState(
  store: RoandMigrationCatalogFlushStore,
  signal?: AbortSignal
): Promise<void> {
  // SAFETY: Returned or mutable Store slots retain their original native missing-method failure.
  return store.flushPendingOrThrowAsync!({
    signal,
    drainToStableGeneration: false
  })
}
