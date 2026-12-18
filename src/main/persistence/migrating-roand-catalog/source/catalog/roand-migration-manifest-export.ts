import { createHash, randomUUID } from 'node:crypto'

import {
  ROAND_MIGRATION_MANIFEST_VERSION,
  parseRoandMigrationManifest
} from '../../../../../shared/roand-migration/roand-migration-manifest-validation'

import type {
  RoandMigrationCatalogPayload,
  RoandMigrationManifest
} from '../../../../../shared/roand-migration/roand-migration-manifest'

import {
  ROAND_MIGRATION_BLOB_KIND_CONTRACTS,
  type RoandMigrationBlobDescriptor
} from '../../../../../shared/roand-migration/roand-migration-blob-transfer'

import {
  roandMigrationAutomationRunHistoryBlob,
  serializeRoandMigrationAutomationRunHistory,
  withRoandMigrationAutomationRunHistory
} from '../../../../../shared/roand-migration/roand-migration-automation-run-history'

import type { SshTarget } from '../../../../../shared/remote-runtime/ssh/ssh-types'
import type { Store } from '../../../loading-store/store'
import { collectRoandMigrationSourceCatalog } from './roand-source-catalog'
import { computeRoandMigrationManifestSha256 } from '../../../../roand/migration/roand-migration-manifest-digest'
import {
  IDENTITY_ROAND_MIGRATION_PATH_REWRITER,
  rewriteRoandMigrationPayloadPaths,
  type RoandMigrationPathRewriter
} from '../../path-rewrite/roand-migration-path-rewrite'

import {
  ROAND_MIGRATION_MANIFEST_TOO_LARGE,
  describeOversizedRoandMigrationPayload
} from '../../../../managed-server/migration/catalog/roand-migration-payload-capacity'

import { formatFileSize } from '../../../../../shared/text/format-bytes'

import { hasDormantState } from '../dormancy/roand-migration-dormant-state'

export type RoandMigrationExportStore = Pick<
  Store,
  | 'collectRoandMigrationSourceDormantState'
  | 'getFolderWorkspaces'
  | 'getProjectGroups'
  | 'getRepos'
> & {
  /** Groups the server's record wins for: still read for row ownership, never exported. */
  serverOwnedProjectGroupIds?: ReadonlySet<string>
}

export type RoandMigrationManifestExportOptions = {
  migrationId?: string
  now?: () => Date
  destinationEnvironmentId?: string
  onlyCatalog?: RoandMigrationCatalogIds
  /** Maps source paths to destination paths before signing; identity for an SSH host. */
  rewrite?: RoandMigrationPathRewriter
  /** Re-export a journal written before run history moved out of the manifest, as it was signed. */
  inlineAutomationRuns?: boolean
}

export type RoandMigrationExportedBlob = {
  descriptor: RoandMigrationBlobDescriptor
  bytes: Buffer
}

export type RoandMigrationManifestExport = {
  manifest: RoandMigrationManifest
  /** The bytes of every blob the manifest names. */
  blobs: RoandMigrationExportedBlob[]
}

export function createRoandMigrationManifest(
  store: RoandMigrationExportStore,
  target: SshTarget,
  options: RoandMigrationManifestExportOptions = {}
): RoandMigrationManifest {
  return exportRoandMigrationManifest(store, target, options).manifest
}

export function exportRoandMigrationManifest(
  store: RoandMigrationExportStore,
  target: SshTarget,
  options: RoandMigrationManifestExportOptions = {}
): RoandMigrationManifestExport {
  const rewrite = options.rewrite ?? IDENTITY_ROAND_MIGRATION_PATH_REWRITER
  const collected = restrictCatalog(
    collectRoandMigrationSourceCatalog(store, target),
    options.onlyCatalog
  )
  const serverOwned = store.serverOwnedProjectGroupIds
  const sourcePayload = serverOwned
    ? {
        ...collected,
        projectGroups: collected.projectGroups.filter((group) => !serverOwned.has(group.id))
      }
    : collected
  const source = {
    sshTargetId: target.id,
    sshTargetGeneration: target.generation ?? null,
    targetLabel: target.label
  }
  const dormantState = store.collectRoandMigrationSourceDormantState(
    source,
    sourcePayload,
    options.destinationEnvironmentId
  )
  // Select dormant state using source identities before rewriting destination paths.
  const rewritten = rewriteRoandMigrationPayloadPaths(
    { ...sourcePayload, ...(hasDormantState(dormantState) ? { dormantState } : {}) },
    rewrite
  )
  const { payload, runHistory } = options.inlineAutomationRuns
    ? { payload: rewritten, runHistory: null }
    : moveAutomationRunsToBlob(rewritten)
  const unsigned = {
    version: ROAND_MIGRATION_MANIFEST_VERSION,
    migrationId: options.migrationId ?? randomUUID(),
    createdAt: (options.now ?? (() => new Date()))().toISOString(),
    source,
    payload,
    ...(options.destinationEnvironmentId
      ? { destinationEnvironmentId: options.destinationEnvironmentId }
      : {})
  }
  try {
    // Sign what the journal and the host read back: the parsed form (the parser keeps only the fields
    // it knows) of the JSON (a value with toJSON serializes differently), never the live objects.
    const { manifestSha256: _unsigned, ...normalized } = parseRoandMigrationManifest({
      ...JSON.parse(JSON.stringify(unsigned)),
      manifestSha256: UNSIGNED_DIGEST
    })
    if (runHistory) {
      // Refuse here what the destination's commit would refuse, while nothing is fenced.
      withRoandMigrationAutomationRunHistory(normalized, runHistory.bytes.toString('utf8'))
    }
    return {
      manifest: { ...normalized, manifestSha256: computeRoandMigrationManifestSha256(normalized) },
      blobs: runHistory ? [runHistory] : []
    }
  } catch (error) {
    if (error instanceof Error && error.message === ROAND_MIGRATION_MANIFEST_TOO_LARGE) {
      throw new Error(describeOversizedRoandMigrationPayload(payload))
    }
    throw error
  }
}

/** Run history scales with every run ever kept, so it travels beside the manifest, never in it. */
function moveAutomationRunsToBlob(payload: RoandMigrationCatalogPayload): {
  payload: RoandMigrationCatalogPayload
  runHistory: RoandMigrationExportedBlob | null
} {
  if (!payload.dormantState?.automationRuns?.length) {
    return { payload, runHistory: null }
  }
  const { automationRuns, ...dormantState } = payload.dormantState
  // The JSON round trip matches what the manifest's own normalization keeps.
  const bytes = Buffer.from(
    serializeRoandMigrationAutomationRunHistory(JSON.parse(JSON.stringify(automationRuns))),
    'utf8'
  )
  const maxBytes = ROAND_MIGRATION_BLOB_KIND_CONTRACTS['automation-run-history'].maxBytes
  if (bytes.length > maxBytes) {
    throw new Error(
      `This SSH host's automation run history is too large to move to its ROAN IDE server ` +
        `(${formatFileSize(bytes.length, 'up')}, limit ${formatFileSize(maxBytes, 'down')}). ` +
        `Delete automations you no longer need from this host's projects; their run history goes ` +
        `with them. Then reconnect. ` +
        `(roand_migration_automation_run_history_too_large)`
    )
  }
  const ref = { sha256: createHash('sha256').update(bytes).digest('hex'), byteLength: bytes.length }
  return {
    payload: {
      ...payload,
      dormantState: { ...dormantState, automationRunHistory: ref }
    },
    runHistory: { descriptor: roandMigrationAutomationRunHistoryBlob(ref), bytes }
  }
}

const UNSIGNED_DIGEST = '0'.repeat(64)

export type RoandMigrationCatalogIds = {
  repositoryIds: ReadonlySet<string>
  folderWorkspaceIds: ReadonlySet<string>
  projectGroupIds: ReadonlySet<string>
}

export function roandMigrationCatalogIds(
  payloads: readonly RoandMigrationCatalogPayload[]
): RoandMigrationCatalogIds {
  return {
    repositoryIds: new Set(payloads.flatMap((p) => p.repositories.map((row) => row.id))),
    folderWorkspaceIds: new Set(payloads.flatMap((p) => p.folderWorkspaces.map((row) => row.id))),
    projectGroupIds: new Set(payloads.flatMap((p) => p.projectGroups.map((row) => row.id)))
  }
}

function restrictCatalog(
  payload: RoandMigrationCatalogPayload,
  ids: RoandMigrationCatalogIds | undefined
): RoandMigrationCatalogPayload {
  if (!ids) {
    return payload
  }
  return {
    repositories: payload.repositories.filter((row) => ids.repositoryIds.has(row.id)),
    folderWorkspaces: payload.folderWorkspaces.filter((row) => ids.folderWorkspaceIds.has(row.id)),
    projectGroups: payload.projectGroups.filter((row) => ids.projectGroupIds.has(row.id))
  }
}
