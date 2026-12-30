import { getAutomationRunRepoId } from '../../../../../shared/automations/history/automation-run-identity'
import type { RoandMigrationManifest } from '../../../../../shared/roand-migration/roand-migration-manifest'
import type { PersistedState } from '../../../../../shared/roan-profiles/persisted-state-types'
import {
  createRoandMigrationSourceScope,
  roandMigrationOwnsRepoId
} from '../catalog/roand-source-scope'

/** Include rows a downgraded build added to moved projects. */
export function subtractRoandMigrationSourceAutomationState(
  state: PersistedState,
  manifest: RoandMigrationManifest
): void {
  const scope = createRoandMigrationSourceScope({
    source: manifest.source,
    catalog: manifest.payload,
    repos: state.repos
  })
  const automationIds = new Set([
    ...(manifest.payload.dormantState?.automations ?? []).map((entry) => entry.id),
    ...state.automations
      .filter(
        (entry) =>
          roandMigrationOwnsRepoId(scope, getAutomationRunRepoId(entry)) &&
          (entry.executionTargetType !== 'ssh' || entry.executionTargetId === scope.targetId)
      )
      .map((entry) => entry.id)
  ])
  const runIds = new Set((manifest.payload.dormantState?.automationRuns ?? []).map((run) => run.id))
  state.automations = state.automations.filter((entry) => !automationIds.has(entry.id))
  state.automationRuns = state.automationRuns.filter(
    (run) => !runIds.has(run.id) && !automationIds.has(run.automationId)
  )
}
