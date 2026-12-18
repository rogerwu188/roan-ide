/** Finished automation runs travel as one blob; the signed manifest carries only its digest, so run
 * history never bounds the manifest. Format changes require a new capability. */
import type { AutomationRun } from '../automations/history/automation-run'
import type { RoandMigrationBlobDescriptor } from './roand-migration-blob-transfer'
import {
  serializeRoandMigrationValue,
  type RoandMigrationAutomationRunHistoryRef,
  type RoandMigrationManifest
} from './roand-migration-manifest'
import { parseRoandMigrationCatalogPayload } from './roand-migration-manifest-validation'
import { requiredRecord } from './roand-migration-dormant-value-validation'

const ROAND_MIGRATION_AUTOMATION_RUN_HISTORY_VERSION = 1

/** Canonical, so a re-export of an unchanged source reproduces the journaled digest. */
export function serializeRoandMigrationAutomationRunHistory(
  runs: readonly AutomationRun[]
): string {
  return serializeRoandMigrationValue({
    version: ROAND_MIGRATION_AUTOMATION_RUN_HISTORY_VERSION,
    runs
  })
}

export function roandMigrationAutomationRunHistoryBlob(
  ref: RoandMigrationAutomationRunHistoryRef
): RoandMigrationBlobDescriptor {
  return { blobKind: 'automation-run-history', key: 'migration', ...ref }
}

/** Blobs the manifest itself names; its commit is refused until they are staged. */
export function roandMigrationManifestBlobs(
  manifest: Pick<RoandMigrationManifest, 'payload'>
): RoandMigrationBlobDescriptor[] {
  const ref = manifest.payload.dormantState?.automationRunHistory
  return ref ? [roandMigrationAutomationRunHistoryBlob(ref)] : []
}

/** The manifest with its runs inline, validated against its own catalog as inline runs would be. */
export function withRoandMigrationAutomationRunHistory<
  T extends Pick<RoandMigrationManifest, 'payload'>
>(manifest: T, text: string): T {
  let document: unknown
  try {
    document = JSON.parse(text)
  } catch {
    throw new Error('roand_migration_automation_run_history_invalid')
  }
  const record = requiredRecord(document, 'roand_migration_automation_run_history_invalid')
  if (record.version !== ROAND_MIGRATION_AUTOMATION_RUN_HISTORY_VERSION) {
    throw new Error('roand_migration_automation_run_history_version_unsupported')
  }
  const { automationRunHistory: _ref, ...dormantState } = manifest.payload.dormantState ?? {}
  return {
    ...manifest,
    payload: parseRoandMigrationCatalogPayload({
      ...manifest.payload,
      dormantState: { ...dormantState, automationRuns: record.runs }
    })
  }
}
