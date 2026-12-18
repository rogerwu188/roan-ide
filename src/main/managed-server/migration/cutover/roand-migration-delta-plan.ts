/** Subtract earlier migrations' currently retained rows/state; export only additions. Never merge overlapping old source copies over server-owned state. */
import type {
  RoandDeltaMovePreview,
  RoandDeltaMoveRow
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type {
  RoandMigrationCatalogPayload,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'
import {
  isRetainedRoandMigrationSourceCutover,
  type RoandMigrationSourceCutover
} from '../../../../shared/roand-migration/roand-migration-source-cutover'

import type { SshTarget } from '../../../../shared/remote-runtime/ssh/ssh-types'
import type { Store } from '../../../persistence/loading-store/store'
import { collectRoandMigrationSourceCatalog } from '../../../persistence/migrating-roand-catalog/source/catalog/roand-source-catalog'
import { listRoandMigrationCutoverChainForTarget } from '../../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import {
  createRoandMigrationManifest,
  roandMigrationCatalogIds,
  type RoandMigrationCatalogIds
} from '../../../persistence/migrating-roand-catalog/source/catalog/roand-migration-manifest-export'
import type { RoandMigrationSnapshotSource } from '../transfers/roand-migration-snapshot-coordinator'
import { collectUntransferredDependentBlockers } from '../../../ssh/targets/ssh-target-roand-dependents'
import type { RoandMigrationPreflightStore } from '../../../ssh/targets/ssh-target-roand-preflight'

export type RoandDeltaSourceStore = RoandMigrationPreflightStore & RoandMigrationSnapshotSource

export function unfinishedRoandDelta(
  chain: readonly RoandMigrationSourceCutover[]
): RoandMigrationSourceCutover | null {
  const head = chain.at(-1)
  return head?.supersedesMigrationId &&
    head.phase !== 'source-retired' &&
    !isRetainedRoandMigrationSourceCutover(head)
    ? head
    : null
}

export function committedRoandMigrationChain(
  chain: readonly RoandMigrationSourceCutover[]
): RoandMigrationSourceCutover[] {
  return (unfinishedRoandDelta(chain) ? chain.slice(0, -1) : chain).filter(
    (cutover) => cutover.phase === 'destination-committed' || cutover.phase === 'source-retired'
  )
}

export function roandDeltaSourceStore(
  store: Store,
  target: SshTarget,
  moved: readonly RoandMigrationSourceCutover[],
  /** Older interrupted deltas may still include server-owned groups. */
  journaled?: RoandMigrationManifest
): RoandDeltaSourceStore {
  const ids = roandMigrationCatalogIds(moved.map((cutover) => cutover.manifest.payload))
  // Never move projects/groups already owned through earlier links.
  const linked = moved.flatMap((cutover) => cutover.linkedRepositoryIds ?? [])
  const linkedGroups = moved.flatMap((cutover) => cutover.linkedProjectGroupIds ?? [])
  const linkedFolders = moved.flatMap((cutover) => cutover.linkedFolderWorkspaceIds ?? [])
  // New rows reference server-owned groups; exporting retained copies could overwrite newer server edits.
  const serverGroups = new Set([...ids.projectGroupIds, ...linkedGroups])
  const exported = new Set(journaled?.payload.projectGroups.map((group) => group.id))
  return roandSourceStoreWithout(
    store,
    target,
    {
      ...ids,
      repositoryIds: new Set([...ids.repositoryIds, ...linked]),
      folderWorkspaceIds: new Set([...ids.folderWorkspaceIds, ...linkedFolders]),
      projectGroupIds: serverGroups
    },
    moved.at(-1)?.destinationEnvironmentId,
    new Set([...serverGroups].filter((id) => !exported.has(id)))
  )
}

export function roandSourceStoreWithout(
  store: Store,
  target: SshTarget,
  owned: RoandMigrationCatalogIds,
  destinationEnvironmentId: string | undefined,
  /** Groups the server's record wins for: never exported, even while a moving row sits in one. */
  serverGroupIds: ReadonlySet<string> = new Set()
): RoandDeltaSourceStore {
  const ownedNow = createRoandMigrationManifest(store, target, {
    destinationEnvironmentId,
    onlyCatalog: owned
  })
  const view = store.createRoandMigrationDeltaView(ownedNow)
  return {
    ...view,
    serverOwnedProjectGroupIds: serverGroupIds,
    getSshTarget: (id) => store.getSshTarget(id),
    getSshRemotePtyLeases: (id) => store.getSshRemotePtyLeases(id),
    readRoandMigrationSourceSnapshotChunk: (...args) =>
      store.readRoandMigrationSourceSnapshotChunk(...args)
  }
}

export type RoandDeltaMovePlan = RoandDeltaMovePreview & {
  manifest: RoandMigrationManifest
  moved: RoandMigrationSourceCutover[]
  head: RoandMigrationSourceCutover
  resumes: RoandMigrationSourceCutover | null
  source: RoandDeltaSourceStore
}

export function planRoandDeltaMove(
  userDataPath: string,
  store: Store,
  target: SshTarget,
  options: { migrationId?: string; now?: () => Date } = {}
): RoandDeltaMovePlan {
  const environmentId = target.roandFence?.environmentId
  if (!environmentId || !target.roandFence?.sourceChangedAt) {
    throw new Error('roand_delta_not_changed')
  }
  const chain = listRoandMigrationCutoverChainForTarget(userDataPath, target.id)
  const resumes = unfinishedRoandDelta(chain)
  const moved = committedRoandMigrationChain(chain)
  const head = chain.at(resumes ? -2 : -1)
  if (
    !head ||
    !isRetainedRoandMigrationSourceCutover(head) ||
    moved.at(-1)?.migrationId !== head.migrationId
  ) {
    throw new Error('roand_delta_no_retained_migration')
  }
  const source = roandDeltaSourceStore(store, target, moved, resumes?.manifest)
  const manifest =
    resumes?.manifest ??
    createRoandMigrationManifest(source, target, {
      migrationId: options.migrationId,
      now: options.now,
      destinationEnvironmentId: environmentId
    })
  const current = collectRoandMigrationSourceCatalog(store, target)
  return {
    sshTargetId: target.id,
    environmentId,
    added: catalogRows(manifest.payload),
    notReflected: notReflected(
      current,
      moved.map((cutover) => cutover.manifest.payload)
    ),
    blockers: collectUntransferredDependentBlockers(source, manifest),
    manifest,
    moved,
    head,
    resumes,
    source
  }
}

function catalogRows(catalog: RoandMigrationCatalogPayload): RoandDeltaMoveRow[] {
  return [
    ...catalog.repositories.map((row) => ({
      kind: 'repository' as const,
      id: row.id,
      label: row.displayName
    })),
    ...catalog.folderWorkspaces.map((row) => ({
      kind: 'folder-workspace' as const,
      id: row.id,
      label: row.name
    })),
    ...catalog.projectGroups.map((row) => ({
      kind: 'project-group' as const,
      id: row.id,
      label: row.name
    }))
  ]
}

/** Rows earlier migrations moved that an older build has since changed or removed. */
function notReflected(
  current: RoandMigrationCatalogPayload,
  movedPayloads: readonly RoandMigrationCatalogPayload[]
): RoandDeltaMovePreview['notReflected'] {
  const latestMoved = new Map<string, { row: RoandDeltaMoveRow; identity: string }>()
  for (const payload of movedPayloads) {
    for (const row of catalogRows(payload)) {
      latestMoved.set(`${row.kind}:${row.id}`, { row, identity: identityOf(payload, row) })
    }
  }
  const currentByKey = new Map(
    catalogRows(current).map((row) => [`${row.kind}:${row.id}`, identityOf(current, row)])
  )
  const edited: RoandDeltaMoveRow[] = []
  const removed: RoandDeltaMoveRow[] = []
  for (const [key, moved] of latestMoved) {
    const identity = currentByKey.get(key)
    if (identity === undefined) {
      removed.push(moved.row)
    } else if (identity !== moved.identity) {
      edited.push(moved.row)
    }
  }
  return { edited, removed }
}

function identityOf(catalog: RoandMigrationCatalogPayload, row: RoandDeltaMoveRow): string {
  switch (row.kind) {
    case 'repository': {
      const repo = catalog.repositories.find((entry) => entry.id === row.id)
      return `${repo?.path}\0${repo?.displayName}`
    }
    case 'folder-workspace': {
      const folder = catalog.folderWorkspaces.find((entry) => entry.id === row.id)
      return `${folder?.folderPath}\0${folder?.name}`
    }
    case 'project-group':
      return catalog.projectGroups.find((entry) => entry.id === row.id)?.name ?? ''
  }
}
