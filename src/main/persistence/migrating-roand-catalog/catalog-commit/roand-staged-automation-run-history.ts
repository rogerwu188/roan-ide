import {
  roandMigrationAutomationRunHistoryBlob,
  withRoandMigrationAutomationRunHistory
} from '../../../../shared/roand-migration/roand-migration-automation-run-history'
import type { RoandMigrationManifest } from '../../../../shared/roand-migration/roand-migration-manifest'
import { readRoandMigrationBlob } from '../blob-transfer/roand-migration-blob-staging'

/** The manifest signs the history's digest, so its rows import with the catalog or not at all. */
export function withStagedAutomationRunHistory(
  manifest: RoandMigrationManifest,
  blobRoot: string
): RoandMigrationManifest {
  const ref = manifest.payload.dormantState?.automationRunHistory
  if (!ref) {
    return manifest
  }
  const descriptor = roandMigrationAutomationRunHistoryBlob(ref)
  return withRoandMigrationAutomationRunHistory(
    manifest,
    readRoandMigrationBlob(manifest, blobRoot, descriptor).toString('utf8')
  )
}
