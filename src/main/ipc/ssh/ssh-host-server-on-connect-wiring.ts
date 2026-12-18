import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import {
  getManagedRoandFenceEnvironmentId,
  managedRoandServerName
} from '../../../shared/remote-runtime/ssh/managed-roand-ssh-owner'
import { listEnvironments } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import { findRoandMigrationSourceCutoverForTarget } from '../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import { abandonRoandConversion } from '../../managed-server/migration/cutover/roand-conversion-abandon'
import { retainRoandMigrationSource } from '../../persistence/migrating-roand-catalog/retained-source/roand-migration-source-retention'
import { enableMovedRoandAutomationsForTarget } from '../../persistence/migrating-roand-catalog/retained-source/roand-migration-moved-automations'
import { hasRoandTemplate } from '../../roand/artifact-slots/roand-artifact-materializer'
import { isRoandHostUnavailableFixableOnHost } from '../../roand/diagnostics/roand-host-unavailable'
import { managedServerUpdateDeps } from '../../ssh/host-server/managed-server-update-deps'
import { ensureRoandManagedTunnel } from '../../managed-server/lifecycle/roand-managed-tunnel'
import { verifyRoandManagedServing } from '../../managed-server/lifecycle/roand-managed-serving-verify'
import { convertSshTargetToManagedRoand } from '../../managed-server/lifecycle/roand-runtime-conversion'
import {
  roandMigrationDestinationFor,
  roandServerAutomationEnablerFor,
  roandServerFolderCatalogFor,
  roandServerRepositoriesFor
} from '../../managed-server/lifecycle/roand-runtime-conversion-wiring'
import { createManagedRoandEnvironment } from '../../managed-server/lifecycle/roand-runtime-deployment'
import type { HostServerOnConnectDeps } from '../../ssh/host-server/ssh-host-server-on-connect'
import {
  censusSshHostRelaysBeforeSession,
  relayTerminalsOnConnect
} from '../../ssh/legacy-relay/endpoints/ssh-host-relay-terminals-on-connect'
import { requireManagedRoandInfrastructure } from '../../managed-server/lifecycle/roand-managed-runtime-context'
import { censusHostRelayTerminalsFor } from '../../ssh/legacy-relay/endpoints/ssh-host-relay-census-for-target'
import { setSshHostServerStatus } from '../../ssh/host-server/ssh-host-server-status'
import { trackSshHostServerEvent } from '../../ssh/host-server/ssh-host-server-telemetry'
import { knownSshHostPlatform } from '../../ssh/remote-host/ssh-host-platform-memo'
import { knownRoandTunnelTransport } from '../../managed-server/lifecycle/roand-tunnel-transport-memo'
import { getSshTargetRegistryStore } from '../../ssh/targets/ssh-target-registry'
import { releaseUnreachableRoandSetup } from '../../managed-server/migration/cutover/roand-unreachable-setup-release'
import { broadcastSshState } from './ssh-renderer-broadcast'
import { connectInFlight } from './ssh-connect-attempt-registry'
import { startLegacyRelayBridge } from '../../ssh/legacy-relay/bridge/legacy-relay-bridge-registry'
import { isBridgeableLease } from '../../ssh/legacy-relay/bridge/legacy-relay-bridge-leases'

export function hostServerOnConnectDeps(userDataPath: string): HostServerOnConnectDeps {
  const registry = getSshTargetRegistryStore()!
  const claims = registry.getRoandRuntimeClaims()
  const store = registry.getRoandMigrationSource()
  const appVersion = getAppEnvironment().getVersion()
  const isRegistered = async (environmentId: string): Promise<boolean> =>
    (await listEnvironments(userDataPath)).some((entry) => entry.id === environmentId)
  return {
    // A fence alone may be unfinished setup; only registered servers count.
    managedEnvironmentId: async (target) => {
      const environmentId = getManagedRoandFenceEnvironmentId(target)
      return environmentId && (await isRegistered(environmentId)) ? environmentId : null
    },
    ensureTunnel: async (environmentId) => {
      await ensureRoandManagedTunnel(userDataPath, environmentId)
    },
    ensureServing: (environmentId) => verifyRoandManagedServing(userDataPath, environmentId),
    retainCommittedSource: async (target) => {
      const head = findRoandMigrationSourceCutoverForTarget(userDataPath, target.id)
      if (head?.phase !== 'destination-committed') {
        return 0
      }
      await retainRoandMigrationSource(userDataPath, head.migrationId, store)
      // Retry what earlier connects could not reach the server to re-enable.
      const environment = (await listEnvironments(userDataPath)).find(
        (entry) => entry.id === head.destinationEnvironmentId
      )
      return environment
        ? enableMovedRoandAutomationsForTarget(
            userDataPath,
            target.id,
            roandServerAutomationEnablerFor(environment)
          )
        : 0
    },
    hasTemplate: hasRoandTemplate,
    recordedUnavailable: (target) =>
      target.managedServerUnavailable?.appVersion === appVersion
        ? target.managedServerUnavailable.reason
        : null,
    recordUnavailable: (target, reason) => {
      if (!isRoandHostUnavailableFixableOnHost(reason)) {
        registry.updateTarget(target.id, { managedServerUnavailable: { reason, appVersion } })
      }
    },
    ...managedServerUpdateDeps(userDataPath),
    isEmptyHost: (target) => {
      // An interrupted empty-host deploy passes its own claim, recorded by its provisioning intent.
      const environmentId = getManagedRoandFenceEnvironmentId(target)
      return claims.preflight(
        target.id,
        environmentId
          ? { environmentId, recorded: target.roandProvisioning !== undefined }
          : undefined
      ).claimable
    },
    relayTerminals: (target) =>
      relayTerminalsOnConnect({
        store,
        targetId: target.id,
        censusHost: async () =>
          censusSshHostRelaysBeforeSession(
            await requireManagedRoandInfrastructure().connectionManager.connect(target),
            target.id
          )
      }),
    deploy: (target) =>
      createManagedRoandEnvironment(userDataPath, {
        name: target.roandProvisioning?.name ?? managedRoandServerName(target),
        sshTargetId: target.id
      }),
    convert: async (target, hostProof) => {
      // COMPAT(legacy-relay-bridge): find the panes old relays still run before the tabs remount.
      if (hostProof?.bridged) {
        await startLegacyRelayBridge(target.id)
      }
      const converted = await convertSshTargetToManagedRoand(userDataPath, {
        sshTargetId: target.id,
        name: managedRoandServerName(target),
        // The connect's own census already answered; a conversion before any session reuses it.
        censusHost: (host) =>
          hostProof ? Promise.resolve(hostProof) : censusHostRelayTerminalsFor(host)(),
        isBridgedPaneLease: isBridgeableLease,
        // Releasing the direct session here would cancel the connect that requested conversion.
        destinationFor: roandMigrationDestinationFor,
        serverRepositoriesFor: roandServerRepositoriesFor,
        serverFolderCatalogFor: roandServerFolderCatalogFor,
        serverAutomationEnablerFor: roandServerAutomationEnablerFor
      })
      // A quiet retry's refusal is not the user's attempt, so it keeps their consent.
      const quiet = connectInFlight.get(target.id)?.quiet?.active === true
      if (converted.outcome === 'converted' || (converted.outcome === 'refused' && !quiet)) {
        // Move-anyway consent covers one attempt; retain it on failure so held-fence verification can resume.
        registry.updateTarget(target.id, { managedServerLeaveBehind: undefined })
      }
      return converted
    },
    abandonDeploy: async (target) => {
      const environmentId =
        getManagedRoandFenceEnvironmentId(target) ??
        getManagedRoandFenceEnvironmentId(registry.getTarget(target.id))
      if (environmentId && !(await isRegistered(environmentId))) {
        claims.release(target.id, environmentId)
        await claims.flush()
      }
    },
    hasUnfinishedConversion: (target) => {
      const head = findRoandMigrationSourceCutoverForTarget(userDataPath, target.id)
      return (
        head !== null &&
        !head.supersedesMigrationId &&
        (head.phase === 'source-fenced' || head.phase === 'destination-staged')
      )
    },
    abandonConversion: async (target) => {
      await abandonRoandConversion({
        userDataPath,
        store,
        claims,
        targetId: target.id,
        destinationFor: roandMigrationDestinationFor
      })
    },
    isFencedBeforeStaging: (target) =>
      findRoandMigrationSourceCutoverForTarget(userDataPath, target.id)?.phase === 'source-fenced',
    releaseUnreachableSetup: (target) =>
      releaseUnreachableRoandSetup({ userDataPath, claims, targetId: target.id }),
    // Read at report time: a deploy or conversion learns the platform while the decision runs.
    report: (target, event) =>
      trackSshHostServerEvent(
        event,
        knownSshHostPlatform(target.id),
        knownRoandTunnelTransport(target.id)
      ),
    progress: (target, phase) => {
      // Cancelled decisions keep running; their progress must not revive connection status.
      const attempt = connectInFlight.get(target.id)
      if (!attempt || attempt.quiet?.active) {
        return
      }
      setSshHostServerStatus(target.id, { kind: 'setting-up', phase })
      broadcastSshState(target.id, {
        targetId: target.id,
        status: 'connecting',
        error: null,
        reconnectAttempt: 0
      })
    }
  }
}
