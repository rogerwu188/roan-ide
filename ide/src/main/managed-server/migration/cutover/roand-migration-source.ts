/** Expose fenced-source checks/release through the cutover port; conversion owns terminal assessment, export and fence acquisition. */
import type { RoandMigrationSourceKind } from '../../../../shared/roand-migration/roand-migration-source-kind'
import type {
  RoandMigrationCatalogPayload,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'
import type { RoandMigrationSourceCutover } from '../../../../shared/roand-migration/roand-migration-source-cutover'
import type {
  RoandMigrationExportedBlob,
  RoandMigrationManifestExportOptions
} from '../../../persistence/migrating-roand-catalog/source/catalog/roand-migration-manifest-export'
import type {
  RoandMigrationFenceResult,
  RoandMigrationFenceState
} from '../../../ssh/migration-source/roand-migration-source-fence'
import type { RoandMigrationTerminalVerdict } from '../../../ssh/migration-source/roand-migration-terminal-gate'

export type RoandMigrationSourceCutoverPort = {
  /** Before every stage and commit; throws unless the fenced source still matches the journal.
   * Returns the bytes of the blobs its manifest names, which that match proves are the journaled ones. */
  verifyFence: (cutover: RoandMigrationSourceCutover) => RoandMigrationExportedBlob[]
  /** Drops the fence, then the journal; only on proof the destination holds nothing. */
  releaseFence: (cutover: RoandMigrationSourceCutover) => Promise<void>
}

type RoandMigrationFenceAcquireArgs = {
  destinationEnvironmentId: string
  destinationName: string
  terminalProof: RoandMigrationTerminalVerdict
  now?: () => Date
  signal?: AbortSignal
}

export type RoandMigrationSource = RoandMigrationSourceCutoverPort & {
  readonly kind: RoandMigrationSourceKind
  readonly journalKey: string
  collectCatalog: () => RoandMigrationCatalogPayload
  /** Rewrite paths before signing; export must not mutate source. */
  exportManifest: (options?: RoandMigrationManifestExportOptions) => RoandMigrationManifest
  /** Before the fence. Loss of contact is `unverifiable`, never `exited`. */
  assessTerminals: () => Promise<RoandMigrationTerminalVerdict>
  retireProvenExitedTerminals: (proof: RoandMigrationTerminalVerdict) => void
  /** Throws when the journal cannot be read: an unreadable record keeps the source fenced. */
  resolveFence: () => RoandMigrationFenceState
  /** Journal, then fence, then flush, then the terminal re-check under the fence. */
  acquireFence: (args: RoandMigrationFenceAcquireArgs) => Promise<RoandMigrationFenceResult>
}
