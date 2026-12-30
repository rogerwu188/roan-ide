/** Read-only export preflight: catalog rows and representable dormant state can migrate; ownership, live leases and untransferred dependencies block. */
import { isLiveSshPtyLease } from '../../../shared/remote-runtime/ssh/ssh-types'
import type { Store } from '../../persistence/loading-store/store'
import type {
  RoandMigrationBlocker,
  RoandMigrationPreflight
} from '../../../shared/roand-migration/roand-migration-preflight'
import {
  createRoandMigrationManifest,
  type RoandMigrationExportStore
} from '../../persistence/migrating-roand-catalog/source/catalog/roand-migration-manifest-export'
import {
  collectTargetCatalogBlockers,
  resolveRoandPreflightTarget
} from './ssh-target-roand-claims'
import { collectUntransferredDependentBlockers } from './ssh-target-roand-dependents'
import {
  preservesRoandMigrationBridgedPanes,
  type RoandMigrationPaneLeasePredicate
} from '../migration-source/roand-migration-bridged-panes'

export type RoandMigrationPreflightStore = RoandMigrationExportStore &
  Pick<
    Store,
    'getSshTarget' | 'getSshRemotePtyLeases' | 'inspectRoandMigrationUntransferredDependencies'
  >

/** `owner` passes the environment's own fence only when its migration journal is on disk. */
export function preflightRoandMigrationExport(
  store: RoandMigrationPreflightStore,
  targetId: string,
  owner?: { environmentId: string; recorded: boolean },
  /** COMPAT(legacy-relay-bridge): leases a bridged proof left running for the bridge. */
  bridgedPtyIds: readonly string[] = []
): RoandMigrationPreflight {
  const resolved = resolveRoandPreflightTarget(store, targetId, owner)
  if ('result' in resolved) {
    return resolved.result
  }
  const { target } = resolved
  const blockers: RoandMigrationBlocker[] = [...collectTargetCatalogBlockers(store, target)]
  const terminalLeases = store
    .getSshRemotePtyLeases(targetId)
    .filter((lease) => isLiveSshPtyLease(lease) && !bridgedPtyIds.includes(lease.ptyId))
    .map(({ ptyId, worktreeId, tabId, leafId, state, updatedAt }) => ({
      ptyId,
      worktreeId,
      tabId,
      leafId,
      state,
      updatedAt
    }))
  if (terminalLeases.length > 0) {
    // A relay PTY cannot move to roand; its work must finish first.
    blockers.push({
      code: 'roand_migration_direct_ssh_terminal_leases',
      category: 'live-or-unverifiable',
      terminalLeases
    })
  }
  blockers.push(
    ...collectUntransferredDependentBlockers(store, createRoandMigrationManifest(store, target))
  )
  return {
    targetId,
    targetLabel: target.label,
    claimable: !blockers.some(isBlockingRoandMigrationBlocker),
    blockers
  }
}

/** Confirmed Move anyway can leave saved state, but desktop drafts that cannot be left still block. */
export function leaveBehindClearsRoandMigrationBlockers(
  store: RoandMigrationPreflightStore & Pick<Store, 'createRoandMigrationLeaveBehindView'>,
  targetId: string,
  bridgedPtyIds: readonly string[] = [],
  isBridgedPaneLease?: RoandMigrationPaneLeasePredicate
): boolean {
  const view = store.createRoandMigrationLeaveBehindView(targetId)
  const preflight = preflightRoandMigrationExport(
    {
      ...view,
      getSshTarget: (id) => store.getSshTarget(id),
      getSshRemotePtyLeases: (id) => store.getSshRemotePtyLeases(id)
    },
    targetId,
    undefined,
    bridgedPtyIds
  )
  const target = store.getSshTarget(targetId)
  return (
    preflight.claimable &&
    target !== undefined &&
    preservesRoandMigrationBridgedPanes(
      createRoandMigrationManifest(view, target).payload,
      store.getSshRemotePtyLeases(targetId),
      bridgedPtyIds,
      isBridgedPaneLease
    )
  )
}

/** Only saved state blocks: a confirmed "Move anyway" may leave it on this desktop. */
export function onlyLeavableRoandMigrationBlockers(
  blockers: readonly RoandMigrationBlocker[]
): boolean {
  const blocking = blockers.filter(isBlockingRoandMigrationBlocker)
  return (
    blocking.length > 0 &&
    blocking.every((blocker) => blocker.code === 'roand_migration_dependent_state')
  )
}

export function isBlockingRoandMigrationBlocker(blocker: RoandMigrationBlocker): boolean {
  return (
    blocker.category !== 'drainable-static-state' &&
    blocker.code !== 'roand_migration_saved_port_forwards'
  )
}
