import { encodePairingOffer } from '../../../shared/remote-runtime/pairing/pairing'
import {
  getPreferredPairingOffer,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { disconnectRegisteredSshTarget } from '../../ipc/ssh/ssh-session-teardown'
import type { RoandMigrationDestinationCatalog } from '../migration/cutover/roand-migration-cutover-coordinator'
import {
  abortRemoteRoandMigrationCatalog,
  commitRemoteRoandMigrationCatalog,
  readRemoteRoandMigrationCatalogState,
  stageRemoteRoandMigrationCatalog
} from '../migration/catalog/roand-migration-catalog-client'
import {
  listRemoteRoandRepositories,
  type RoandServerRepository
} from '../migration/linking/roand-server-repositories'
import {
  stageRemoteRoandMigrationBlobChunk,
  stageRemoteRoandMigrationSnapshotChunk
} from '../migration/transfers/roand-migration-chunk-client'
import { readRemoteRoandMigrationCapabilities } from '../migration/catalog/roand-migration-capabilities-client'
import { abortRemoteRoandMigrationCatalogByReference } from '../migration/catalog/roand-migration-catalog-reference-client'
import {
  enableRemoteRoandAutomation,
  type EnableServerAutomation
} from '../../persistence/migrating-roand-catalog/retained-source/roand-migration-moved-automations'
import { censusHostRelayTerminalsFor } from '../../ssh/legacy-relay/endpoints/ssh-host-relay-census-for-target'
import { isBridgeableLease } from '../../ssh/legacy-relay/bridge/legacy-relay-bridge-leases'
import type { RoandManagedConversionArgs } from './roand-runtime-conversion'

import {
  listRemoteRoandFolderCatalog,
  type RoandServerFolderCatalog
} from '../migration/linking/roand-server-folder-workspaces'

export function roandMigrationDestinationFor(
  environment: KnownRuntimeEnvironment
): RoandMigrationDestinationCatalog {
  const pairingCode = encodePairingOffer(getPreferredPairingOffer(environment))
  const options = environment.runtimeId ? { expectedRuntimeId: environment.runtimeId } : {}
  return {
    readState: (manifest) => readRemoteRoandMigrationCatalogState(pairingCode, manifest, options),
    stage: (manifest) => stageRemoteRoandMigrationCatalog(pairingCode, manifest, options),
    commit: (manifest) => commitRemoteRoandMigrationCatalog(pairingCode, manifest, options),
    abort: (manifest) => abortRemoteRoandMigrationCatalog(pairingCode, manifest, options),
    abortByReference: (manifest) =>
      abortRemoteRoandMigrationCatalogByReference(pairingCode, manifest, options),
    stageChunk: (request) => stageRemoteRoandMigrationSnapshotChunk(pairingCode, request, options),
    readCapabilities: () => readRemoteRoandMigrationCapabilities(pairingCode, options),
    stageBlobChunk: (request) => stageRemoteRoandMigrationBlobChunk(pairingCode, request, options)
  }
}

export function roandServerRepositoriesFor(
  environment: KnownRuntimeEnvironment
): Promise<RoandServerRepository[]> {
  const pairingCode = encodePairingOffer(getPreferredPairingOffer(environment))
  return listRemoteRoandRepositories(
    pairingCode,
    environment.runtimeId ? { expectedRuntimeId: environment.runtimeId } : {}
  )
}

export function roandServerFolderCatalogFor(
  environment: KnownRuntimeEnvironment
): Promise<RoandServerFolderCatalog> {
  const pairingCode = encodePairingOffer(getPreferredPairingOffer(environment))
  return listRemoteRoandFolderCatalog(
    pairingCode,
    environment.runtimeId ? { expectedRuntimeId: environment.runtimeId } : {}
  )
}

export function roandServerAutomationEnablerFor(
  environment: KnownRuntimeEnvironment
): EnableServerAutomation {
  const pairingCode = encodePairingOffer(getPreferredPairingOffer(environment))
  const options = environment.runtimeId ? { expectedRuntimeId: environment.runtimeId } : {}
  return (automation) => enableRemoteRoandAutomation(pairingCode, automation, options)
}

export function conversionCollaborators(): Pick<
  RoandManagedConversionArgs,
  | 'destinationFor'
  | 'serverRepositoriesFor'
  | 'serverFolderCatalogFor'
  | 'serverAutomationEnablerFor'
  | 'censusHost'
  | 'isBridgedPaneLease'
  | 'releaseDirectSession'
> {
  return {
    destinationFor: roandMigrationDestinationFor,
    serverRepositoriesFor: roandServerRepositoriesFor,
    serverFolderCatalogFor: roandServerFolderCatalogFor,
    serverAutomationEnablerFor: roandServerAutomationEnablerFor,
    censusHost: (target) => censusHostRelayTerminalsFor(target)(),
    isBridgedPaneLease: isBridgeableLease,
    releaseDirectSession: disconnectRegisteredSshTarget
  }
}
