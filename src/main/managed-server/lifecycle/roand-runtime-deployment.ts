// Target claims preserve environment identity so interrupted deploys resume the same registration.
import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { randomUUID } from 'node:crypto'
import { assertRuntimeEnvironmentNotReconciling } from '../../../shared/remote-runtime/host-catalog/runtime-environment-reconciliation-record'
import { listEnvironments } from '../../../shared/remote-runtime/host-store/runtime-environment-store'
import { addManagedRoandEnvironment } from '../../../shared/remote-runtime/host-store/runtime-environment-managed-roand-store'
import {
  getRoandSshDeployment,
  redactRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import {
  ROAND_MANAGED_REMOTE_PORT,
  type RoandManagedDeferral,
  type RoandManagedDeployResult
} from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { getManagedRoandFenceEnvironmentId } from '../../../shared/remote-runtime/ssh/managed-roand-ssh-owner'
import { runTargetLifecycle } from '../../ipc/ssh/ssh-target-lifecycle-queue'
import { materializeRoandArtifact } from '../../roand/artifact-slots/roand-artifact-materializer'
import {
  closeRoandManagedTunnel,
  ensureRoandManagedTunnel,
  startRoandManagedTunnel
} from './roand-managed-tunnel'
import { recoverInterruptedRoandActivation } from '../activation/roand-activation-recovery'
import { wakeAlreadyActiveRoand } from './roand-already-active-wake'
import { readRoandActivationRecord } from '../activation/roand-activation-record-store'
import { resolveRoandRemoteContext, type RoandRemoteContext } from '../install/roand-remote-context'
import { deployRoand } from '../install/roand-remote-deploy'
import { holdWslForSshUpgrade } from '../../wsl/execution/wsl-ssh-upgrade-hold'
import {
  adoptRunningRoandVersion,
  type RoandRunningAdoption
} from '../activation/roand-running-version-adoption'
import { readLocalFullVersion } from '../install/remote-versioned-install'

import { ROAND_ACTIVATION_POLICY_REFUSED_CODE } from '../activation/roand-installed-activation'
import { pruneManagedRoandVersions } from './roand-managed-version-gc'
import { tunneledRoandPairingCode } from './roand-tunneled-pairing'
import { resolveRoandMigrationFence } from '../../ssh/migration-source/roand-migration-source-fence'
import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import { findCollidingEnvironmentName } from '../../../shared/remote-runtime/host-catalog/runtime-environment-name-collision'
import { deployedRoandTunnelChecks } from './roand-managed-tunnel-identity'
import {
  isForceableRoandDeferral,
  managedRoandDeployPolicy,
  managedRoandSlot,
  probeManagedRoandReadiness,
  requireManagedRoandInfrastructure
} from './roand-managed-runtime-context'

export async function createManagedRoandEnvironment(
  userDataPath: string,
  args: {
    name: string
    sshTargetId: string
    force?: boolean
    signal?: AbortSignal
    migration?: boolean
  }
): Promise<RoandManagedDeployResult> {
  return runTargetLifecycle(args.sshTargetId, async () => {
    const { connectionManager, targetStore, claims } = requireManagedRoandInfrastructure()
    const environmentId =
      getManagedRoandFenceEnvironmentId(targetStore.getTarget(args.sshTargetId)) ?? randomUUID()
    // Duplicate/name checks before an add: a crash-zeroed list (#18766) must read as empty here.
    const environments = await listEnvironments(userDataPath, { recoverBlankStore: true })
    const registered = environments.find((entry) => entry.id === environmentId)
    if (registered) {
      assertRuntimeEnvironmentNotReconciling(registered)
      if (getRoandSshDeployment(registered)?.sshTargetId !== args.sshTargetId) {
        throw new Error('The SSH target is owned by a server that is not deployed on it.')
      }
    }
    const namesake = findCollidingEnvironmentName(
      environments.filter((entry) => entry.id !== environmentId),
      args.name
    )
    if (namesake) {
      throw new Error(`A server named "${namesake.name}" already exists.`)
    }
    const current = targetStore.getTarget(args.sshTargetId)
    if (args.migration) {
      assertMigrationFence(userDataPath, current, environmentId, args.name)
    }
    const claimed = claims.claim(args.sshTargetId, environmentId, {
      ...(args.migration ? {} : { deployName: args.name }),
      ownerRecorded:
        Boolean(args.migration) || Boolean(current?.roandProvisioning) || Boolean(registered)
    })
    await claims.flush(args.signal)
    const targetGeneration = claimed.generation
    if (targetGeneration === undefined) {
      throw new Error('The SSH registration for this host’s ROAN IDE server has no durable generation.')
    }
    if (registered && getRoandSshDeployment(registered)?.sshTargetGeneration !== targetGeneration) {
      throw new Error('The saved ROAN IDE server for this host has a stale SSH target generation.')
    }
    let environmentRegistered = false
    try {
      const connection = await connectionManager.connect(claimed)
      let context = await resolveRoandRemoteContext(claimed, connection, args.signal)
      const slot = managedRoandSlot(context, ROAND_MANAGED_REMOTE_PORT, args.signal)
      const recovery = await recoverInterruptedRoandActivation(slot)
      if (recovery.outcome === 'pending' || recovery.outcome === 'refused') {
        throw new Error(recovery.reason)
      }
      if (recovery.outcome === 'recovered') {
        context = { ...context, activationRecord: await readRoandActivationRecord(slot) }
      }
      if (registered) {
        environmentRegistered = true
        const current = await ensureRoandManagedTunnel(userDataPath, registered.id)
        const activeVersion = context.activationRecord.active
        if (!activeVersion) {
          throw new Error('This host’s ROAN IDE server has no active runtime version.')
        }
        return {
          outcome: 'already-current',
          environment: redactRuntimeEnvironment(current),
          activeVersion
        }
      }
      const localRoandDir = await materializeRoandArtifact(context.serverTarget, {
        signal: args.signal
      })
      // Adopt before upload: only the paired incumbent can count terminals; redeploy would defer.
      const localVersion = readLocalFullVersion(localRoandDir)
      const adopted = args.force
        ? null
        : await adoptRunningRoandVersion(slot, context.activationRecord, localVersion)
      const { active } = context.activationRecord
      if (!adopted && !args.force && active && active !== localVersion) {
        // Wake may observe a peer's changed record; census admission must use that same record.
        context = { ...context, activationRecord: await readRoandActivationRecord(slot) }
      }
      const serving: DeployedRoand | RoandManagedDeferral =
        adopted ??
        (await deployOwnRoand(context, { ...slot, conn: connection }, localRoandDir, args))
      if ('outcome' in serving) {
        return serving
      }
      // Read the bound port: the preferred port may belong to another host process.
      const tunnel = deployedRoandTunnelChecks(serving.readiness, serving.reprobe)
      const localPort = await startRoandManagedTunnel(
        environmentId,
        claimed,
        connection,
        tunnel.remotePort,
        { ...tunnel, preferredPort: ROAND_MANAGED_REMOTE_PORT }
      )
      const environment = await addManagedRoandEnvironment(userDataPath, {
        id: environmentId,
        name: args.name,
        pairingCode: tunneledRoandPairingCode(tunnel.readiness(), localPort),
        roandDeployment: {
          sshTargetId: claimed.id,
          sshTargetGeneration: targetGeneration,
          localPort,
          remotePort: ROAND_MANAGED_REMOTE_PORT
        }
      })
      environmentRegistered = true
      return {
        outcome: serving.created ? 'created' : 'already-current',
        environment: redactRuntimeEnvironment(environment),
        activeVersion: serving.version
      }
    } finally {
      if (!environmentRegistered) {
        await closeRoandManagedTunnel(environmentId).catch(() => undefined)
      }
    }
  })
}

type DeployedRoand = RoandRunningAdoption & { created?: true }

async function deployOwnRoand(
  context: RoandRemoteContext<SshTarget>,
  slot: ReturnType<typeof managedRoandSlot>,
  localRoandDir: string,
  args: { force?: boolean; signal?: AbortSignal }
): Promise<DeployedRoand | RoandManagedDeferral> {
  // Windows can idle out a loopback WSL distro mid-upload; keep it running for this deploy.
  const hold = await holdWslForSshUpgrade(context, args.signal)
  try {
    return await deployHeldRoand(context, slot, localRoandDir, args)
  } finally {
    hold?.release()
  }
}

async function deployHeldRoand(
  context: RoandRemoteContext<SshTarget>,
  slot: ReturnType<typeof managedRoandSlot>,
  localRoandDir: string,
  args: { force?: boolean; signal?: AbortSignal }
): Promise<DeployedRoand | RoandManagedDeferral> {
  const appVersion = getAppEnvironment().getVersion()
  const deployResult = await deployRoand({
    ...slot,
    localRoandDir,
    target: context.serverTarget,
    ...managedRoandDeployPolicy(context, appVersion, args.force ? 'force' : 'connect'),
    force: args.force,
    appVersion
  })
  if (deployResult.outcome === 'installed-not-activated') {
    return {
      outcome: 'deferred',
      candidateVersion: deployResult.fullVersion,
      code: deployResult.code,
      reason: deployResult.reason,
      forceable:
        isForceableRoandDeferral(deployResult) ||
        deployResult.code === ROAND_ACTIVATION_POLICY_REFUSED_CODE
    }
  }
  if (deployResult.outcome === 'already-active') {
    await wakeAlreadyActiveRoand(slot)
  }
  const reprobe = () =>
    probeManagedRoandReadiness(context, localRoandDir, deployResult.fullVersion, args.signal)
  const readiness = await reprobe()
  await pruneManagedRoandVersions({
    slot,
    serverTarget: context.serverTarget,
    activeVersion: deployResult.fullVersion,
    readiness
  })
  return {
    version: deployResult.fullVersion,
    readiness,
    reprobe,
    ...(deployResult.outcome === 'already-active' ? {} : { created: true as const })
  }
}

function assertMigrationFence(
  userDataPath: string,
  target: SshTarget | undefined,
  environmentId: string,
  name: string
): void {
  const fence = target ? resolveRoandMigrationFence(userDataPath, target) : null
  if (
    fence?.state !== 'fenced' ||
    fence.cutover.destinationEnvironmentId !== environmentId ||
    fence.cutover.destinationName !== name
  ) {
    throw new Error('roand_migration_fence_required')
  }
}
