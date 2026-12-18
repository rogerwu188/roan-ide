import { resolveEnvironment } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import {
  isRoandUncountedTerminalsDeferral,
  ROAND_UPDATE_TERMINALS_RUNNING_CODE
} from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import {
  getRoandSshDeployment,
  type KnownRuntimeEnvironment,
  type RoandSshDeploymentLink
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { getManagedRoandFenceEnvironmentId } from '../../../shared/remote-runtime/ssh/managed-roand-ssh-owner'
import type { ServeReadiness } from '../../server/serve-readiness'
import { computeLocalRoandBuildHash } from '../install/roand-local-build-hash'

import type { RoandHostTarget } from '../install/roand-host-transport'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import {
  admitConfirmedIncumbent,
  admitRoandRecordForIntent,
  type RoandUpdateIntent
} from './roand-managed-update-decision'
import {
  type RoandTerminalCensus,
  UNVERIFIABLE_ROAND_TERMINAL_CENSUS
} from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import { probeActiveRoandReadiness } from '../activation/roand-active-readiness'
import { resolveRoandRemoteContext, type RoandRemoteContext } from '../install/roand-remote-context'
import { ROAND_INSTALL_MODEL } from '../install/remote-install-model'
import { computeRemoteInstallDir } from '../install/remote-versioned-install'
import {
  getSshConnectionManager,
  getSshTargetRegistryStore
} from '../../ssh/targets/ssh-target-registry'

const ROAND_BIND_HOST = '127.0.0.1'

// Pinned slots must fail on absent markers rather than silently use host Node.
const MANAGED_ROAND_LEGACY_NODE_PATH = ''

export function requireManagedRoandInfrastructure() {
  const targetStore = requireManagedRoandTargetStore()
  const connectionManager = getSshConnectionManager()
  if (!connectionManager) {
    throw new Error('SSH is unavailable on this client; this host’s ROAN IDE server is unverifiable.')
  }
  return { connectionManager, targetStore, claims: targetStore.getRoandRuntimeClaims() }
}

export function requireManagedRoandTargetStore() {
  const targetStore = getSshTargetRegistryStore()
  if (!targetStore) {
    throw new Error('SSH target state is unavailable; this host’s ROAN IDE server is unverifiable.')
  }
  return targetStore
}

export const WSL_HOST_SERVER_ACTION_MESSAGE =
  'ROAN IDE runs this server in a WSL distro for you. To stop it, remove the WSL host in ROAN IDE; to remove the host without contacting its distro, run `roan environment forget --environment <name> --yes`.'

export async function requireManagedRoandEnvironment(
  userDataPath: string,
  selector: string
): Promise<{ environment: KnownRuntimeEnvironment; deployment: RoandSshDeploymentLink }> {
  const environment = await resolveEnvironment(userDataPath, selector)
  const deployment = getRoandSshDeployment(environment)
  // #49180: a WSL host's server is stopped by removing the host, not by these SSH actions.
  if (environment.roandDeployment?.kind === 'wsl') {
    throw new Error(WSL_HOST_SERVER_ACTION_MESSAGE)
  }
  if (!deployment || environment.connectionDependency !== 'ssh-tunnel') {
    throw new Error('This server is not managed through an roand SSH deployment.')
  }
  return { environment, deployment }
}

export async function resolveLinkedRoandContext(
  environment: KnownRuntimeEnvironment,
  deployment: RoandSshDeploymentLink,
  signal?: AbortSignal
): Promise<RoandRemoteContext> {
  const { connectionManager, targetStore } = requireManagedRoandInfrastructure()
  const target = targetStore.getTarget(deployment.sshTargetId)
  if (
    !target ||
    target.generation !== deployment.sshTargetGeneration ||
    getManagedRoandFenceEnvironmentId(target) !== environment.id
  ) {
    throw new Error('The SSH registration for this host’s ROAN IDE server is no longer valid.')
  }
  const connection = await connectionManager.connect(target)
  return resolveRoandRemoteContext(target, connection, signal)
}

export function managedRoandSlot(
  context: RoandRemoteContext<RoandHostTarget>,
  port: number,
  signal?: AbortSignal
) {
  return {
    conn: context.connection,
    host: context.host,
    remoteHome: context.remoteHome,
    nodePath: MANAGED_ROAND_LEGACY_NODE_PATH,
    userDataDir: context.userDataDir,
    bindHost: ROAND_BIND_HOST,
    port,
    signal
  }
}

export function managedRoandInstallDir(
  context: RoandRemoteContext<RoandHostTarget>,
  version: string
): string {
  return computeRemoteInstallDir(
    ROAND_INSTALL_MODEL,
    context.remoteHome,
    version,
    context.host.pathFlavor
  )
}

/** Accept readiness only from the build this client holds. */
export function probeManagedRoandReadiness(
  context: RoandRemoteContext<RoandHostTarget>,
  localRoandDir: string,
  fullVersion: string,
  signal?: AbortSignal
): Promise<ServeReadiness> {
  return probeActiveRoandReadiness(
    {
      conn: context.connection,
      host: context.host,
      remoteInstallDir: managedRoandInstallDir(context, fullVersion),
      signal
    },
    { buildHash: computeLocalRoandBuildHash(localRoandDir), fullVersion }
  )
}

export function managedRoandDeployPolicy(
  context: Pick<RoandRemoteContext<RoandHostTarget>, 'activationRecord'>,
  appVersion: string,
  intent: RoandUpdateIntent,
  /** Update anyway's confirmed incumbent: a build activated since then is refused. */
  confirmed?: { incumbentVersion: string | null }
): {
  census: RoandTerminalCensus
  recountCensus: () => Promise<RoandTerminalCensus>
  releaseIncumbentAdmission: () => Promise<void>
  censusRecord: RoandActivationRecord
  admitRecord: (record: RoandActivationRecord, candidateVersion: string) => string | null
} {
  // Only the active daemon can count sessions; guessing zero risks restarting live terminals.
  const census: RoandTerminalCensus = context.activationRecord.active
    ? UNVERIFIABLE_ROAND_TERMINAL_CENSUS
    : { liveSessions: 0, startedSinceActivation: 0, daemonProtocolVersion: null }
  return {
    census,
    recountCensus: async () => census,
    releaseIncumbentAdmission: async () => {},
    censusRecord: context.activationRecord,
    // Only the fenced read can reject newer migrated state or rolled-back builds on this unlinked path.
    admitRecord: confirmed
      ? admitConfirmedIncumbent(
          admitRoandRecordForIntent(intent, appVersion),
          confirmed.incumbentVersion
        )
      : admitRoandRecordForIntent(intent, appVersion)
  }
}

// Force can override live terminal counts, and an answered uncounted census once the planner proves no daemon is running.
export function isForceableRoandDeferral(deferral: { code: string; forceable?: true }): boolean {
  return (
    deferral.code === ROAND_UPDATE_TERMINALS_RUNNING_CODE ||
    (deferral.forceable === true && isRoandUncountedTerminalsDeferral(deferral.code))
  )
}
