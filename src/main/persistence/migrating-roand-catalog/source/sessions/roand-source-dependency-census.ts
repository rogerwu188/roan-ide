import type { RoandMigrationManifest } from '../../../../../shared/roand-migration/roand-migration-manifest'
import {
  ROAND_MIGRATION_DEPENDENCY_KINDS,
  type RoandMigrationDependencyKind
} from '../../../../../shared/roand-migration/roand-migration-preflight'
import type { PersistedState } from '../../../../../shared/roan-profiles/persisted-state-types'
import type { TerminalScrollbackSnapshotStorage } from '../../../../pty/scrollback/terminal-scrollback-snapshots'
import {
  inspectRoandMigrationSourceSessions,
  type RoandMigrationSourceSessionInspection
} from './roand-source-session-dependencies'
import {
  collectRoandMigrationSourceDormantState,
  roandMigrationLeavesBehind
} from '../dormancy/roand-source-dormant-state'
import {
  createRoandMigrationSourceScope,
  roandMigrationOwnerMatchesScope,
  roandMigrationPartitionScope,
  type RoandMigrationSourceScope
} from '../catalog/roand-source-scope'
import { paneBelongsToTabs } from '../../../../../shared/workspace-session/workspace-session-pane-ownership'

export type RoandMigrationSourceDependencyCensus = {
  totalCount: number
  counts: Record<RoandMigrationDependencyKind, number>
  /** Blocker names and remedies where available. */
  names?: Partial<Record<RoandMigrationDependencyKind, string[]>>
}

export function collectRoandMigrationUntransferredDependencyCensus(
  state: PersistedState,
  manifest: RoandMigrationManifest,
  storage?: TerminalScrollbackSnapshotStorage
): RoandMigrationSourceDependencyCensus {
  const scope = createRoandMigrationSourceScope({
    source: manifest.source,
    catalog: manifest.payload,
    repos: state.repos
  })
  const sessions = inspectRoandMigrationSourceSessions(state, {
    hostId: scope.hostId,
    ownerMatches: (ownerKey, partitionHostId) =>
      roandMigrationOwnerMatchesScope(
        ownerKey,
        roandMigrationPartitionScope(scope, partitionHostId)
      )
  })
  const dormant = collectRoandMigrationSourceDormantState(
    state,
    manifest.source,
    manifest.payload,
    storage,
    manifest.destinationEnvironmentId
  )
  const counts: Record<RoandMigrationDependencyKind, number> = {
    ...dormant.blockedCounts,
    'terminal-lease': state.sshRemotePtyLeases.filter(
      (lease) => lease.targetId === scope.targetId && lease.state !== 'terminated'
    ).length,
    // Retained recoveries can stay behind; the terminal gate still requires exit.
    'terminal-recovery': roandMigrationLeavesBehind(state, scope.targetId)
      ? 0
      : countTerminalRecoveryState(state, scope, sessions)
  }
  return {
    counts,
    totalCount: ROAND_MIGRATION_DEPENDENCY_KINDS.reduce((total, kind) => total + counts[kind], 0),
    names: {
      ...(dormant.blockedSessionItems.length > 0
        ? { 'workspace-session': dormant.blockedSessionItems }
        : {}),
      ...(dormant.runningAutomationItems.length > 0
        ? { 'automation-run': dormant.runningAutomationItems }
        : {})
    }
  }
}

// The terminal gate proves recovery leases exited; hook aliases add no independent terminal ownership.
function countTerminalRecoveryState(
  state: PersistedState,
  scope: RoandMigrationSourceScope,
  sessions: RoandMigrationSourceSessionInspection
): number {
  return state.migrationUnsupportedPtyEntries.filter(
    (entry) =>
      roandMigrationOwnerMatchesScope(entry.worktreeId, scope) ||
      (entry.tabId ? sessions.tabIds.has(entry.tabId) : false) ||
      sessions.ptyIds.has(entry.ptyId) ||
      (entry.paneKey ? paneBelongsToTabs(entry.paneKey, sessions.tabIds) : false)
  ).length
}
