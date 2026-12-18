import type { FolderWorkspace } from '../folder-workspaces/folder-workspace-types'
import type { Automation } from '../automations/automation-definition'
import type { AutomationRun } from '../automations/history/automation-run'
import type { RoandMigrationManifestVersion } from './roand-migration-manifest-validation'
import type { ProjectGroup } from '../project/groups/project-group-types'
import type { Repo } from '../repository/repo-types'
import type { SparsePreset } from '../worktree/create-types'
import type { WorkspaceLineage, WorktreeLineage } from '../worktree/lineage-types'
import type { WorktreeMeta } from '../worktree/meta-types'
import type { RetiredNameRegistry } from '../worktree/naming/retired-name-registry'
import type { WorkspaceSessionState } from '../workspace-session/workspace-session-state-types'
import type { RoandMigrationClientStatePayload } from './roand-migration-client-state'
import type {
  RoandMigrationSnapshotUploadState,
  RoandMigrationTerminalScrollbackSnapshot
} from './roand-migration-scrollback'
import type { RoandMigrationBlobUploadState } from './roand-migration-blob-transfer'

import { isRecord } from './roand-migration-manifest-fields'

/** The relay-era SSH source: on the wire it never carries `kind` (see roand-migration-source-kind). */
export type RoandMigrationSshManifestSource = {
  sshTargetId: string
  sshTargetGeneration: number | null
  targetLabel: string
}

/** Explicit desktop WSL project scope prevents destination path inference; generation orders delta moves. */
export type RoandMigrationLocalWslManifestSource = {
  kind: 'local-wsl'
  distro: string
  /** The distro's registry id, when known: a re-registered distro of the same name is another one. */
  distroGuid?: string
  scopeRepoIds: string[]
  scopeFolderWorkspaceIds: string[]
  generation: number
}

export type RoandMigrationManifestSource =
  | RoandMigrationSshManifestSource
  | RoandMigrationLocalWslManifestSource

export type RoandMigrationCatalogPayload = {
  repositories: Repo[]
  projectGroups: ProjectGroup[]
  folderWorkspaces: FolderWorkspace[]
  dormantState?: RoandMigrationDormantStatePayload
}

export type RoandMigrationDormantWorktreeMeta = {
  sourceKey: string
  worktreeId: string
  meta: WorktreeMeta
}

export type RoandMigrationDormantWorktreeLineage = {
  sourceKey: string
  worktreeId: string
  lineage: WorktreeLineage
}

export type RoandMigrationDormantWorkspaceLineage = {
  sourceKey: string
  childWorkspaceKey: string
  lineage: WorkspaceLineage
}

export type RoandMigrationDormantRetiredNames = {
  repoId: string
  registry: RetiredNameRegistry
}

export type RoandMigrationDormantRetirementNamespace = {
  sourceNamespaceKeys: string[]
  namespaceKey: string
  registry: RetiredNameRegistry
}

export type RoandMigrationAutomationRunHistoryRef = {
  sha256: string
  byteLength: number
}

export type RoandMigrationDormantStatePayload = {
  version: 1
  worktreeMeta: RoandMigrationDormantWorktreeMeta[]
  worktreeLineage: RoandMigrationDormantWorktreeLineage[]
  workspaceLineage: RoandMigrationDormantWorkspaceLineage[]
  sparsePresets: SparsePreset[]
  retiredWorktreeNames: RoandMigrationDormantRetiredNames[]
  retiredWorktreeNamespaces: RoandMigrationDormantRetirementNamespace[]
  workspaceSession?: WorkspaceSessionState
  terminalScrollbackSnapshots?: RoandMigrationTerminalScrollbackSnapshot[]
  automations?: Automation[]
  /** Inline runs, as older desktops send them; never alongside `automationRunHistory`. */
  automationRuns?: AutomationRun[]
  /** Digest of the runs sent as an `automation-run-history` blob, so history never bounds the manifest. */
  automationRunHistory?: RoandMigrationAutomationRunHistoryRef
  /** Client-owned durable intent projected to the destination authority. */
  clientState?: RoandMigrationClientStatePayload
}

export type RoandMigrationManifest = {
  version: RoandMigrationManifestVersion
  migrationId: string
  createdAt: string
  source: RoandMigrationManifestSource
  payload: RoandMigrationCatalogPayload
  /** Destination runtime identity used to re-key desktop routing after commit. */
  destinationEnvironmentId?: string
  manifestSha256: string
}

export type RoandMigrationImportReceipt = {
  version: RoandMigrationManifestVersion
  migrationId: string
  manifestSha256: string
  source: RoandMigrationManifestSource
  importedAt: string
  repositoryIds: string[]
  projectGroupIds: string[]
  folderWorkspaceIds: string[]
}

export type RoandMigrationStagedCatalog = {
  version: RoandMigrationManifestVersion
  manifest: RoandMigrationManifest
  stagedAt: string
}

export type RoandMigrationCatalogState =
  | {
      state: 'absent'
      migrationId: string
      manifestSha256: string
    }
  | {
      state: 'staged'
      migrationId: string
      manifestSha256: string
      stagedAt: string
      snapshotUploads?: RoandMigrationSnapshotUploadState[]
      /** Blobs staged so far; absent from hosts without the blob channel. */
      blobUploads?: RoandMigrationBlobUploadState[]
    }
  | {
      state: 'committed'
      migrationId: string
      manifestSha256: string
      receipt: RoandMigrationImportReceipt
    }

export type RoandMigrationCatalogAbortResult = RoandMigrationCatalogState & {
  aborted: boolean
  durableAbsent?: true
}

export type RoandMigrationCatalogReference = Pick<
  RoandMigrationManifest,
  'migrationId' | 'manifestSha256'
>

/** An abort by reference: no receipt, since an evicted one is rebuilt only from the manifest. */
export type RoandMigrationCatalogReferenceAbortResult = RoandMigrationCatalogReference & {
  state: 'absent' | 'committed'
  aborted: boolean
  durableAbsent?: true
  /** The receipt was flushed before this answer; older hosts never send it. */
  durableCommitted?: true
}

export function roandMigrationManifestHashInput(
  manifest: Omit<RoandMigrationManifest, 'manifestSha256'>
): string {
  return serializeRoandMigrationValue(manifest)
}

export function serializeRoandMigrationValue(value: unknown): string {
  return JSON.stringify(canonicalizeJsonValue(value))
}

function canonicalizeJsonValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(canonicalizeJsonValue)
  }
  if (!isRecord(value)) {
    return value
  }
  return Object.fromEntries(
    Object.entries(value)
      .filter(([, entry]) => entry !== undefined)
      .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))
      .map(([key, entry]) => [key, canonicalizeJsonValue(entry)])
  )
}
