import {
  ROAND_UPDATE_CHATS_RUNNING_CODE,
  ROAND_UPDATE_CHATS_UNCOUNTED_CODE,
  type RoandManagedPendingMigrationRow,
  type RoandManagedRuntimeStatus
} from '../../../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { countRoandTerminals } from '../../../../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import type { RoandMigrationBlocker } from '../../../../../../shared/roand-migration/roand-migration-preflight'
import { translate } from '@/i18n/i18n'
import type { Translate } from '@/i18n/use-translate'
import {
  ROAND_HOST_NEWER_DEFERRAL_CODE,
  ROAND_UPDATE_WSL_MOVE_RUNNING_CODE
} from '../../../../../../shared/remote-runtime/wsl-hosts/wsl-host-types'
import { dependencyKindLabel } from './managed-server-dependency-kinds'

export function migrationPhaseLabel(
  phase: RoandManagedPendingMigrationRow['phase'],
  t: Translate = translate
): string {
  switch (phase) {
    case 'source-fenced':
      return t('auto.components.settings.managedServers.phase.fenced', 'Host locked')
    case 'destination-staged':
      return t('auto.components.settings.managedServers.phase.staged', 'Copy staged')
    case 'destination-committed':
      return t('auto.components.settings.managedServers.phase.committed', 'Copy committed')
    case 'source-retired':
      return t('auto.components.settings.managedServers.phase.retired', 'Finished')
  }
}

export function recoveryLabel(
  recovery: NonNullable<RoandManagedRuntimeStatus['recovery']>,
  t: Translate = translate
): string {
  switch (recovery.operation) {
    case 'activate':
      return t(
        'auto.components.settings.managedServers.recovery.activate',
        'An update was interrupted'
      )
    case 'rollback':
      return t(
        'auto.components.settings.managedServers.recovery.rollback',
        'A rollback was interrupted'
      )
    case 'decommission':
      return t(
        'auto.components.settings.managedServers.recovery.decommission',
        'A stop was interrupted'
      )
  }
}

/** `null` counts are unknown, never zero: the server did not answer. */
export function terminalCensusLabel(
  terminals: RoandManagedRuntimeStatus['terminals'],
  t: Translate = translate
): string {
  const count = countRoandTerminals(terminals)
  if (count === null) {
    return t(
      'auto.components.settings.managedServers.terminals.unknown',
      'Running terminals: unknown'
    )
  }
  return t(
    'auto.components.settings.managedServers.terminals.count',
    'Running terminals: {{count}}',
    { count }
  )
}

/** Copy for Update anyway; it states only what the forced update was verified to keep. */
export function forceUpdateMessage(t: Translate = translate, uncounted = false): string {
  if (uncounted) {
    return uncountedForceUpdateMessage(t)
  }
  return t(
    'auto.components.settings.managedServers.row.forceUpdate',
    'Terminals are running on this host. They keep running through the update, and their panes reconnect when ROAN IDE’s server restarts.'
  )
}

/** Copy for forcing past a terminal count nobody answered: in-process terminals end with the restart. */
export function uncountedForceUpdateMessage(t: Translate = translate): string {
  return t(
    'auto.components.settings.managedServers.row.forceUpdateUncounted',
    'ROAN IDE couldn’t count the terminals on this host. The update goes ahead only if no terminal daemon is running there, and any terminals ROAN IDE’s server runs itself will end.'
  )
}

export function conversionBlockerLabel(blocker: RoandMigrationBlocker): string {
  switch (blocker.code) {
    case 'roand_migration_target_not_found':
      return translate(
        'auto.components.settings.managedServers.blocker.notFound',
        'The SSH host is gone.'
      )
    case 'roand_migration_target_owned':
    case 'roand_migration_owner_unrecorded':
      return translate(
        'auto.components.settings.managedServers.blocker.owned',
        'ROAN IDE already runs on this SSH host.'
      )
    case 'roand_migration_direct_ssh_repositories':
    case 'roand_migration_direct_ssh_folder_workspaces':
      return translate(
        'auto.components.settings.managedServers.blocker.catalog',
        'Projects on this host cannot move yet.'
      )
    case 'roand_migration_direct_ssh_terminal_leases':
      return translate(
        'auto.components.settings.managedServers.blocker.terminals',
        'Terminals on this host are still running ({{count}}). Close them first.',
        { count: blocker.terminalLeases.length }
      )
    case 'roand_migration_saved_port_forwards':
      return translate(
        'auto.components.settings.managedServers.blocker.portForwards',
        'Saved port forwards stay with the SSH host.'
      )
    case 'roand_migration_dependent_state':
      return translate(
        'auto.components.settings.managedServers.blocker.dependents',
        'State that cannot move yet: {{kinds}}.',
        {
          kinds: blocker.dependencies
            .map((dependency) => `${dependencyKindLabel(dependency.kind)} (${dependency.count})`)
            .join(', ')
        }
      )
    case 'roand_migration_dependency_unverifiable':
      return translate(
        'auto.components.settings.managedServers.blocker.unverifiable',
        'ROAN IDE could not read its saved {{sources}}, so it cannot tell what would move.',
        { sources: blocker.sources.map(dependencyKindLabel).join(', ') }
      )
  }
}

// Main's refusal codes, grouped by what the user does next; its English `reason` never reaches UI.
const LIVE_TERMINAL_CODES = new Set([
  'roand_initial_runtime_live',
  'roand_update_strands_live_terminals',
  'roand_update_terminals_running',
  'roand_update_ends_in_process_terminals',
  'roand_rollback_orphans_live_terminals',
  'roand_rollback_strands_live_terminals',
  'roand_recovery_orphans_live_terminals',
  'roand_stop_still_running'
])
const UNVERIFIABLE_CODES = new Set([
  'roand_initial_runtime_unverifiable',
  'roand_update_terminal_census_unavailable',
  'roand_update_daemon_protocol_unverifiable',
  'roand_incumbent_identity_unverifiable',
  'roand_candidate_preflight_unanswered',
  'roand_rollback_active_identity_unverifiable',
  'roand_rollback_census_unavailable',
  'roand_rollback_daemon_protocol_unverifiable',
  'roand_rollback_snapshot_unverifiable',
  'roand_recovery_census_required',
  'roand_recovery_unverifiable',
  'roand_stop_cancel_unverifiable'
])
const MIGRATION_CODES = new Set([
  'roand_rollback_migration_in_progress',
  'roand_rollback_crosses_migration'
])

export function managedServerOutcomeLabel(
  result: {
    outcome: string
    code?: string
    verdict?: string
  },
  t: Translate = translate
): string {
  const code = result.code ?? ''
  if (code === 'roand_stop_active_environment') {
    return t(
      'auto.components.settings.managedServers.outcome.defaultServerRowMenu',
      'Not done: this server is the default host for new projects. Change the default from a server’s ⋯ menu before stopping it.'
    )
  }
  // Checked before verdicts: Stop reports a held host as unverifiable.
  if (code === 'roand_activation_recovery_required') {
    return t(
      'auto.components.settings.managedServers.outcome.recoveryRequired',
      'Not done: an interrupted update or stop holds this host. Use Recover or Cancel stop if ROAN IDE offers it, then try again.'
    )
  }
  if (code === 'roand_snapshot_space_insufficient') {
    return t(
      'auto.components.settings.managedServers.outcome.snapshotSpace',
      'Not done: this host has no room for the copy ROAN IDE takes before updating. Free space on the host, then try again.'
    )
  }
  if (code === 'roand_activation_policy_refused') {
    return t(
      'auto.components.settings.managedServers.outcome.policyRefused',
      'Not done: ROAN IDE won’t activate this build on this host. Check the host and update again, or update ROAN IDE first if a newer ROAN IDE last ran it.'
    )
  }
  if (code === ROAND_HOST_NEWER_DEFERRAL_CODE) {
    return t(
      'auto.components.settings.managedServers.outcome.hostNewer',
      'Not done: a newer ROAN IDE last ran this host’s server. Update ROAN IDE, then try again.'
    )
  }
  if (code === 'roand_candidate_preflight_failed') {
    return t(
      'auto.components.settings.managedServers.outcome.preflightFailed',
      'Not done: the new ROAN IDE server failed its startup check on this host, so ROAN IDE left the host as it was.'
    )
  }
  if (code === ROAND_UPDATE_CHATS_RUNNING_CODE) {
    return t(
      'auto.components.settings.managedServers.outcome.chatsRunning',
      'Not done yet: chats are running on this host. Update when they finish.'
    )
  }
  if (code === ROAND_UPDATE_CHATS_UNCOUNTED_CODE) {
    return t(
      'auto.components.settings.managedServers.outcome.chatsUncounted',
      'Not done yet: this host’s server can’t say whether chats are running, and updating would end them. Update when the host is idle.'
    )
  }
  if (result.verdict === 'live' || LIVE_TERMINAL_CODES.has(code)) {
    return t(
      'auto.components.settings.managedServers.outcome.live',
      'Not done: terminals or kept chats on this server are still active. Close them and try again.'
    )
  }
  if (result.verdict === 'unverifiable' || UNVERIFIABLE_CODES.has(code)) {
    return t(
      'auto.components.settings.managedServers.outcome.unverifiable',
      'Not done: ROAN IDE couldn’t confirm what is running on this server. Try again when the host is reachable.'
    )
  }
  if (code === ROAND_UPDATE_WSL_MOVE_RUNNING_CODE) {
    return t(
      'auto.components.settings.managedServers.outcome.wslMoveRunning',
      'Not done: a project is moving onto this server. ROAN IDE updates it once the move finishes.'
    )
  }
  if (MIGRATION_CODES.has(code)) {
    return t(
      'auto.components.settings.managedServers.outcome.migration',
      'Not done: a move onto this server is unfinished. Resume it first.'
    )
  }
  if (code === 'roand_outgoing_stop_incomplete') {
    return t(
      'auto.components.settings.managedServers.outcome.stopIncomplete',
      'Not done: ROAN IDE couldn’t confirm the current server exited, so it did not start the update. Check roand.log in the server’s install folder under ~/.roan-remote on the host before trying again.'
    )
  }
  if (code === 'roand_rollback_stop_incomplete') {
    return t(
      'auto.components.settings.managedServers.outcome.rollbackStopIncomplete',
      'Not done: ROAN IDE couldn’t confirm the current server exited, so it did not roll back. Check roand.log in the server’s install folder under ~/.roan-remote on the host before trying again.'
    )
  }
  if (result.outcome === 'deferred' || result.outcome === 'pending') {
    return t(
      'auto.components.settings.managedServers.outcome.deferred',
      'Not done yet: the server isn’t ready for this. Try again later.'
    )
  }
  return t(
    'auto.components.settings.managedServers.outcome.failed',
    'ROAN IDE couldn’t finish this on the server. Try again.'
  )
}
