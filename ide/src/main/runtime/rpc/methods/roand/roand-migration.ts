import type { z } from 'zod'
import {
  RoandMigrationCatalogParams,
  RoandMigrationCatalogReferenceParams,
  RoandMigrationCommitCatalogParams
} from '../../../../../shared/rpc-contract/host-management/roand-migration-params'
import { parseRoandMigrationManifest } from '../../../../../shared/roand-migration/roand-migration-manifest-validation'
import { RoandMigrationSnapshotChunkRequestSchema } from '../../../../../shared/roand-migration/roand-migration-scrollback'
import { RoandMigrationBlobChunkRequestSchema } from '../../../../../shared/roand-migration/roand-migration-blob-transfer'
import { assertRoandMigrationManifestDigest } from '../../../../roand/migration/roand-migration-manifest-digest'
import { assertRoandMigrationSourceServedHere } from '../../../../roand/migration/roand-migration-wsl-destination'
import { defineMethod, type RpcContext } from '../../core'

export const ROAND_MIGRATION_METHODS = [
  defineMethod({
    name: 'roand.migration.stageCatalog',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationCatalogParams,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.stageRoandMigrationCatalog(migrationManifest(params), {
        signal: context.signal
      })
    }
  }),
  defineMethod({
    name: 'roand.migration.commitCatalog',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationCommitCatalogParams,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.commitStagedRoandMigrationCatalog(migrationManifest(params), {
        signal: context.signal,
        ...(params.expectedBlobs ? { expectedBlobs: params.expectedBlobs } : {})
      })
    }
  }),
  defineMethod({
    name: 'roand.migration.stageSnapshotChunk',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationSnapshotChunkRequestSchema,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.stageRoandMigrationSnapshotChunk(params)
    }
  }),
  // A separate method, not a field on stageSnapshotChunk: an older host would strip the field and
  // stage the bytes as a snapshot.
  defineMethod({
    name: 'roand.migration.stageBlobChunk',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationBlobChunkRequestSchema,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.stageRoandMigrationBlobChunk(params)
    }
  }),
  defineMethod({
    name: 'roand.migration.abortCatalog',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationCatalogParams,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.abortStagedRoandMigrationCatalog(migrationManifest(params), {
        signal: context.signal
      })
    }
  }),
  // Why a reference: a source fenced on a manifest no request can carry must still be releasable.
  defineMethod({
    name: 'roand.migration.abortCatalogByReference',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationCatalogReferenceParams,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.abortStagedRoandMigrationCatalogByReference(params, {
        signal: context.signal
      })
    }
  }),
  defineMethod({
    name: 'roand.migration.catalogState',
    permission: 'host-admin',
    share: 'not-shared',
    params: RoandMigrationCatalogParams,
    handler: async (params, context) => {
      requireMigrationRuntimeClient(context)
      return context.runtime.getRoandMigrationCatalogState(migrationManifest(params))
    }
  })
]

function migrationManifest(params: z.infer<typeof RoandMigrationCatalogParams>) {
  const manifest = parseRoandMigrationManifest(params.manifest)
  // Raw, not parsed: parsing drops fields this host predates, which a newer client signed.
  assertRoandMigrationManifestDigest(params.manifest)
  assertRoandMigrationSourceServedHere(manifest.source)
  return manifest
}

function requireMigrationRuntimeClient(context: RpcContext): void {
  if (context.clientKind !== 'runtime' || !context.pairedDeviceId) {
    throw new Error('roand_migration_runtime_client_required')
  }
}
