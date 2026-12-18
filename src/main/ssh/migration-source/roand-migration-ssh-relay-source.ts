import { ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND } from '../../../shared/roand-migration/roand-migration-source-kind'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import { collectRoandMigrationSourceCatalog } from '../../persistence/migrating-roand-catalog/source/catalog/roand-source-catalog'
import type { Store } from '../../persistence/loading-store/store'
import { createRoandMigrationManifest } from '../../persistence/migrating-roand-catalog/source/catalog/roand-migration-manifest-export'
import { IDENTITY_ROAND_MIGRATION_PATH_REWRITER } from '../../persistence/migrating-roand-catalog/path-rewrite/roand-migration-path-rewrite'
import type {
  RoandMigrationSource,
  RoandMigrationSourceCutoverPort
} from '../../managed-server/migration/cutover/roand-migration-source'
import { assertRoandMigrationSourceUnchanged } from './roand-migration-source-assertions'
import {
  fenceRoandMigrationSource,
  releaseRoandMigrationFence,
  resolveRoandMigrationFence
} from './roand-migration-source-fence'
import {
  assessRoandMigrationTerminals,
  retireProvenExitedLeases,
  type CensusHostRelayTerminals
} from './roand-migration-terminal-gate'
import type { SshTargetRoandClaims } from '../targets/ssh-target-roand-claims'
import type { RoandMigrationPreflightStore } from '../targets/ssh-target-roand-preflight'
import type { RoandMigrationPaneLeasePredicate } from './roand-migration-bridged-panes'

type SshRelayCutoverDeps = {
  userDataPath: string
  store: RoandMigrationPreflightStore
  claims: SshTargetRoandClaims
  /** Rebuild copied stores for every check so later edits remain visible. */
  freshSource?: () => RoandMigrationPreflightStore
  signal?: AbortSignal
}

export function sshRelayMigrationCutoverPort(
  deps: SshRelayCutoverDeps
): RoandMigrationSourceCutoverPort {
  return {
    verifyFence: (cutover) =>
      assertRoandMigrationSourceUnchanged(
        { userDataPath: deps.userDataPath, store: deps.freshSource?.() ?? deps.store },
        cutover
      ),
    releaseFence: (cutover) => releaseRoandMigrationFence(deps, cutover)
  }
}

export function createSshRelayMigrationSource(
  deps: SshRelayCutoverDeps & {
    store: RoandMigrationPreflightStore &
      Pick<Store, 'getSshRemotePtyLeases' | 'markSshRemotePtyLease'>
    target: SshTarget
    /** Every relay endpoint on the host's account; without it exit can never be proven. */
    censusHost?: CensusHostRelayTerminals | null
    isBridgedPaneLease?: RoandMigrationPaneLeasePredicate
  }
): RoandMigrationSource {
  const { userDataPath, store, target } = deps
  return {
    ...sshRelayMigrationCutoverPort(deps),
    kind: ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND,
    journalKey: target.id,
    collectCatalog: () => collectRoandMigrationSourceCatalog(store, target),
    exportManifest: (options = {}) =>
      createRoandMigrationManifest(store, target, {
        ...options,
        rewrite: IDENTITY_ROAND_MIGRATION_PATH_REWRITER
      }),
    assessTerminals: () => assessRoandMigrationTerminals(store, target.id, deps.censusHost),
    retireProvenExitedTerminals: (proof) => retireProvenExitedLeases(store, target.id, proof),
    resolveFence: () => resolveRoandMigrationFence(userDataPath, target),
    acquireFence: (args) =>
      fenceRoandMigrationSource({
        userDataPath,
        store,
        claims: deps.claims,
        targetId: target.id,
        isBridgedPaneLease: deps.isBridgedPaneLease,
        ...args
      })
  }
}
