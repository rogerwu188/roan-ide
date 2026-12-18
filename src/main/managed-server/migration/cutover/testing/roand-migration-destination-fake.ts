import { vi, type Mock } from 'vitest'
import type {
  RoandMigrationCatalogState,
  RoandMigrationManifest
} from '../../../../../shared/roand-migration/roand-migration-manifest'
import { parseRoandMigrationManifest } from '../../../../../shared/roand-migration/roand-migration-manifest-validation'
import { advertisedRoandMigrationDestinationCapabilities } from '../../../../roand/migration/roand-migration-destination-capabilities'
import { assertRoandMigrationManifestDigest } from '../../../../roand/migration/roand-migration-manifest-digest'
import type { Store } from '../../../../persistence/loading-store/store'
import type { RoandMigrationDestinationCatalog } from '../roand-migration-cutover-coordinator'

type Catalog = RoandMigrationDestinationCatalog

export type FakeRoandMigrationDestination = { commits: number } & {
  [Method in keyof Catalog]: Mock<Catalog[Method]>
}

/** Model idempotent stage and receipt-keyed commit with separate catalog state for each migration, including later deltas. */
export function fakeRoandMigrationDestination(): FakeRoandMigrationDestination {
  const states = new Map<string, 'absent' | 'staged' | 'committed'>()
  const stateOf = (manifest: Pick<RoandMigrationManifest, 'migrationId'>) =>
    states.get(manifest.migrationId) ?? 'absent'
  const view = (manifest: RoandMigrationManifest): RoandMigrationCatalogState => {
    const state = stateOf(manifest)
    const base = { migrationId: manifest.migrationId, manifestSha256: manifest.manifestSha256 }
    if (state === 'committed') {
      return {
        ...base,
        state,
        receipt: {
          version: 1,
          migrationId: manifest.migrationId,
          manifestSha256: manifest.manifestSha256,
          source: manifest.source,
          importedAt: '2026-10-01T00:00:00.000Z',
          repositoryIds: [],
          projectGroupIds: [],
          folderWorkspaceIds: []
        }
      }
    }
    return state === 'staged'
      ? { ...base, state, stagedAt: '2026-10-01T00:00:00.000Z', snapshotUploads: [] }
      : { ...base, state }
  }
  const destination: FakeRoandMigrationDestination = {
    commits: 0,
    readState: vi.fn<Catalog['readState']>(async (manifest: RoandMigrationManifest) =>
      view(manifest)
    ),
    stage: vi.fn<Catalog['stage']>(async (manifest: RoandMigrationManifest) => {
      if (stateOf(manifest) === 'absent') {
        states.set(manifest.migrationId, 'staged')
      }
      return view(manifest)
    }),
    commit: vi.fn<Catalog['commit']>(async (manifest: RoandMigrationManifest) => {
      if (stateOf(manifest) === 'staged') {
        states.set(manifest.migrationId, 'committed')
        destination.commits += 1
      }
      return view(manifest)
    }),
    abort: vi.fn<Catalog['abort']>(async (manifest: RoandMigrationManifest) => {
      const aborted = stateOf(manifest) === 'staged'
      if (aborted) {
        states.set(manifest.migrationId, 'absent')
      }
      return { ...view(manifest), aborted, ...(aborted ? {} : { durableAbsent: true as const }) }
    }),
    abortByReference: vi.fn<Catalog['abortByReference']>(async (manifest) => {
      const identity = {
        migrationId: manifest.migrationId,
        manifestSha256: manifest.manifestSha256
      }
      if (stateOf(manifest) === 'committed') {
        return { ...identity, state: 'committed', aborted: false }
      }
      const aborted = stateOf(manifest) === 'staged'
      states.delete(manifest.migrationId)
      return { ...identity, state: 'absent', aborted, durableAbsent: true }
    }),
    stageChunk: vi.fn<Catalog['stageChunk']>(),
    readCapabilities: vi.fn<Catalog['readCapabilities']>(async () => []),
    stageBlobChunk: vi.fn<Catalog['stageBlobChunk']>()
  }
  return destination
}

/** A host server's real import, behind manifests sent as the RPC handler receives them. */
export function storeBackedRoandMigrationDestination(server: Store): Catalog {
  const sent = (manifest: RoandMigrationManifest): RoandMigrationManifest => {
    const raw = JSON.parse(JSON.stringify(manifest))
    assertRoandMigrationManifestDigest(raw)
    return parseRoandMigrationManifest(raw)
  }
  return {
    readState: async (manifest) => server.getRoandMigrationCatalogState(sent(manifest)),
    stage: async (manifest) => server.stageRoandMigrationCatalog(sent(manifest)),
    commit: async (manifest) => server.commitStagedRoandMigrationCatalog(sent(manifest)),
    abort: async (manifest) => {
      const result = server.abortStagedRoandMigrationCatalog(sent(manifest))
      return result.aborted ? result : { ...result, durableAbsent: true as const }
    },
    abortByReference: async (reference) =>
      server.abortStagedRoandMigrationCatalogByReference(reference),
    stageChunk: async (request) => server.stageRoandMigrationSnapshotChunk(request),
    readCapabilities: async () => advertisedRoandMigrationDestinationCapabilities(),
    stageBlobChunk: async (request) => server.stageRoandMigrationBlobChunk(request)
  }
}
