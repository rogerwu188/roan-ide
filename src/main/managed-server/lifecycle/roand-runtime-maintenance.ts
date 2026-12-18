import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { redactRuntimeEnvironment } from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import type {
  RoandManagedDeployResult,
  RoandManagedPastLiveTerminals
} from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'

import { materializeRoandArtifact } from '../../roand/artifact-slots/roand-artifact-materializer'
import { holdWslForSshUpgrade } from '../../wsl/execution/wsl-ssh-upgrade-hold'
import { wakeAlreadyActiveRoand } from './roand-already-active-wake'
import {
  clearManagedRoandUpdateDeferral,
  recordManagedRoandUpdateDeferral
} from './roand-managed-update-deferrals'

import {
  isForceableRoandDeferral,
  managedRoandSlot,
  probeManagedRoandReadiness,
  resolveLinkedRoandContext
} from './roand-managed-runtime-context'

import type { requireManagedRoandEnvironment } from './roand-managed-runtime-context'

import type { RoandRemoteContext } from '../install/roand-remote-context'
import { deployRoand } from '../install/roand-remote-deploy'
import type { RoandDeployOptions } from '../install/roand-remote-deploy'
import type { RoandUpdateForce } from '../activation/roand-update-plan'
import { ROAND_ACTIVATION_POLICY_REFUSED_CODE } from '../activation/roand-installed-activation'
import {
  pruneManagedRoandVersions,
  pruneSupersededRoandCandidates
} from './roand-managed-version-gc'

import { clearRoandUpdateFailedThisLaunch } from './roand-managed-update-failure-memory'
import {
  admitConfirmedIncumbent,
  admitRoandRecordForIntent,
  managedRoandUpdateForce
} from './roand-managed-update-decision'
import { collectManagedTerminalCensus } from './roand-terminal-census-client'
import { updateTerminalCounts } from '../activation/roand-fenced-stop'
import { refreshMaintainedRoandPairing } from './roand-maintenance-pairing-refresh'
import type { LifecycleArgs } from './roand-managed-lifecycle'
import { withManagedRoandLifecycle, followLaunchedServerPort } from './roand-managed-lifecycle'

export async function updateManagedRoandEnvironment(
  userDataPath: string,
  args: LifecycleArgs & {
    force?: boolean
    pastLiveTerminals?: RoandManagedPastLiveTerminals
    endInProcessTerminals?: boolean
  }
): Promise<RoandManagedDeployResult> {
  const { pastLiveTerminals } = args
  // Update anyway keeps Update's version admission even if a caller also passed force.
  const intent = args.force && !pastLiveTerminals ? 'force' : 'update'
  return await withManagedRoandLifecycle(userDataPath, args.selector, async (managed) => {
    const admitIntent = admitRoandRecordForIntent(intent, getAppEnvironment().getVersion())
    // Checked under the host fence: another desktop may have activated a build since the confirm.
    const admitRecord: NonNullable<RoandDeployOptions['admitRecord']> = pastLiveTerminals
      ? admitConfirmedIncumbent(admitIntent, pastLiveTerminals.incumbentVersion)
      : admitIntent
    // A confirmed uncounted census needs full force, which still requires proof no daemon is running.
    const force = managedRoandUpdateForce(args)
    const result = await runManagedRoandUpdate(
      userDataPath,
      managed,
      await resolveLinkedRoandContext(managed.environment, managed.deployment, args.signal),
      { signal: args.signal, force, admitRecord }
    )
    // A completed manual update clears automatic failure suppression; deferred attempts do not.
    if (result.outcome !== 'deferred') {
      clearRoandUpdateFailedThisLaunch({ kind: 'ssh', id: managed.deployment.sshTargetId })
    }
    return result
  })
}

export async function runManagedRoandUpdate(
  userDataPath: string,
  { environment, deployment }: Awaited<ReturnType<typeof requireManagedRoandEnvironment>>,
  context: RoandRemoteContext,
  args: {
    force?: RoandUpdateForce
    signal?: AbortSignal
    localRoandDir?: string
    admitRecord?: RoandDeployOptions['admitRecord']
  }
): Promise<RoandManagedDeployResult> {
  const { signal } = args
  // Windows can idle out a loopback WSL distro mid-upload; keep it running for this update.
  const hold = await holdWslForSshUpgrade(context, signal)
  try {
    signal?.throwIfAborted()
    const { countFirst, ...recount } = updateTerminalCounts((options) =>
      collectManagedTerminalCensus(
        userDataPath,
        environment,
        context.activationRecord,
        undefined,
        options
      )
    )
    const census = await countFirst()
    const localRoandDir =
      args.localRoandDir ?? (await materializeRoandArtifact(context.serverTarget, { signal }))
    const slot = managedRoandSlot(context, deployment.remotePort, signal)
    const result = await deployRoand({
      ...slot,
      localRoandDir,
      target: context.serverTarget,
      census,
      ...recount,
      censusRecord: context.activationRecord,
      force: args.force,
      appVersion: getAppEnvironment().getVersion(),
      ...(args.admitRecord ? { admitRecord: args.admitRecord } : {})
    })
    if (result.outcome === 'installed-not-activated') {
      const deferral = {
        outcome: 'deferred' as const,
        candidateVersion: result.fullVersion,
        code: result.code,
        reason: result.reason,
        // Force may override policy deferrals, including a newer host build.
        forceable:
          isForceableRoandDeferral(result) || result.code === ROAND_ACTIVATION_POLICY_REFUSED_CODE
      }
      // Policy refusal is final for this host, not a transient update to retry.
      if (result.code !== ROAND_ACTIVATION_POLICY_REFUSED_CODE) {
        recordManagedRoandUpdateDeferral(environment.id, deferral, context.activationRecord)
      }
      await pruneSupersededRoandCandidates(slot, context.serverTarget, result.fullVersion)
      return deferral
    }
    clearManagedRoandUpdateDeferral(environment.id)
    const alreadyActive = result.outcome === 'already-active'
    const managed = { environmentId: environment.id, hostLabel: context.target.label }
    const started = alreadyActive && (await wakeAlreadyActiveRoand(slot, managed))
    const readiness = await probeManagedRoandReadiness(
      context,
      localRoandDir,
      result.fullVersion,
      signal
    )
    await pruneManagedRoandVersions({
      slot,
      serverTarget: context.serverTarget,
      activeVersion: result.fullVersion,
      readiness
    })
    const updated = await refreshMaintainedRoandPairing(userDataPath, environment.id, readiness)
    if (started || result.outcome !== 'already-active') {
      await followLaunchedServerPort(userDataPath, environment.id)
    }
    return {
      outcome: result.outcome === 'already-active' ? 'already-current' : 'updated',
      environment: redactRuntimeEnvironment(updated),
      activeVersion: result.fullVersion
    }
  } finally {
    hold?.release()
  }
}
