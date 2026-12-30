import type { WslHostDeferredUpdate } from '../../../shared/remote-runtime/wsl-hosts/wsl-host-types'
import type { WslRoandLaunch, WslRoandDeployOptions } from './wsl-roand-launch-contract'
/** D1/D2b/D8 reuse SSH installation, activation journals/fences and admission over wsl.exe. C5 pairs through the reported loopback port. */
import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { ROAND_MANAGED_REMOTE_PORT } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type { ServeReadiness } from '../../server/serve-readiness'
import { recoverInterruptedRoandActivation } from '../../managed-server/activation/roand-activation-recovery'
import { readRoandActivationRecord } from '../../managed-server/activation/roand-activation-record-store'
import { materializeRoandArtifact } from '../../roand/artifact-slots/roand-artifact-materializer'
import type { RoandHostTransport } from '../../managed-server/install/roand-host-transport'
import { roandBoundPort } from '../../managed-server/lifecycle/roand-managed-bound-port'
import { managedRoandSlot } from '../../managed-server/lifecycle/roand-managed-runtime-context'
import { isWaitingRoandUpdateDeferral } from '../../managed-server/lifecycle/roand-managed-auto-update'
import { clearRoandUpdateFailedThisLaunch } from '../../managed-server/lifecycle/roand-managed-update-failure-memory'
import type { RoandUpdateIntent } from '../../managed-server/lifecycle/roand-managed-update-decision'
import type { RoandActivationRecord } from '../../managed-server/activation/roand-activation-record'
import { errorMessage } from '../../../shared/errors/error-message'
import { pruneWslRoandVersionsUntilClean } from './wsl-roand-version-gc-memo'
import { pruneSupersededRoandCandidates } from '../../managed-server/lifecycle/roand-managed-version-gc'
import { wakeAlreadyActiveRoand } from '../../managed-server/lifecycle/roand-already-active-wake'
import { RoandActiveReadinessError } from '../../managed-server/activation/roand-active-readiness'
import { WslDistroNotRunningError } from './wsl-roand-connection-errors'
import { refuseUninstalled } from './wsl-roand-install-refusal'
import {
  deployRoand,
  type RoandDeployOptions
} from '../../managed-server/install/roand-remote-deploy'
import { isWslMoveUnderwayOnHost } from '../../persistence/moving-wsl-projects/orchestration/wsl-move-running-moves'
import { readLocalFullVersion } from '../../managed-server/install/remote-versioned-install'
import { createWslDistroHolder } from '../discovery/wsl-distro-holder'

import { defaultWslRoandEnvironmentId, wslRoandHostTarget } from './wsl-roand-environment-id'
import { readWslDistroRegistryIdShared } from '../discovery/wsl-distro-registry-id'
import type { WslRoandHostTarget } from './wsl-roand-host-target'
import { createWslRoandHostTransport } from './wsl-roand-host-transport'
import { holdWslDistroWithContext } from './wsl-roand-held-context'
import { deployWslRoandWithOneFence } from './wsl-roand-one-fence-deploy'
import { removeFailedFreshWslRoandInstall } from './wsl-roand-failed-install-removal'
import {
  probeWslActiveRoand,
  readWslRoandPid,
  type WslRoandLaunchMode
} from './wsl-roand-active-probe'
import { relaunchAsWslHost } from './wsl-roand-host-relaunch'
import { wslRoandConnectStateHints } from './wsl-roand-connect-state-snapshot'
import { readWslRoandIncumbent, type WslRoandIncumbent } from './wsl-roand-incumbent'
import { adoptUnrecordedWslRoand } from './wsl-roand-instance-adoption'
import {
  admitWslRoandLaunch,
  readRestoredWslRoandRecord,
  recordWslRoandUpdateFailure,
  wslRoandDeferredUpdate,
  wslRoandDeferralFailure,
  wslRoandDeployPolicy
} from './wsl-roand-update-admission'
import { withOwnBuildLaunchEnv } from './wsl-roand-own-build-launch-env'
import { WSL_NODE_RUNTIME_DOWNLOAD_BUDGET } from '../execution/wsl-node-runtime-download-budget'

/** Until the persisted deployment record (C7) assigns one, the environment is keyed per distro. */
export { defaultWslRoandEnvironmentId }
const userDataPath = (): string => getAppEnvironment().getPath('userData')

export async function deployAndLaunchWslRoand(
  distro: string,
  options: WslRoandDeployOptions = {}
): Promise<WslRoandLaunch> {
  const name = distro.trim()
  if (!name) {
    throw new Error('A WSL distro name is required')
  }
  const target = wslRoandHostTarget(name, options)
  const conn = options.createTransport?.(target) ?? createWslRoandHostTransport({ target })
  try {
    return await launchOverTransport(name, target, conn, options)
  } finally {
    conn.dispose?.()
  }
}

async function launchOverTransport(
  name: string,
  target: WslRoandHostTarget,
  transport: RoandHostTransport,
  options: WslRoandDeployOptions
): Promise<WslRoandLaunch> {
  const { signal } = options
  let ownBuildVersion: string | null = null
  // Set by the serving probe; readyLaunch reads the pid itself for any other version.
  let probed: { fullVersion: string; pid: number | null } | null = null
  const conn = withOwnBuildLaunchEnv(transport, () => ownBuildVersion)
  // Acquire a holder before launch or WSL can idle-stop roand's distro.
  const holder = options.holder ?? createWslDistroHolder({ userDataPath: userDataPath() })
  // Read GUID alongside deploy; failure leaves the record without one.
  const distroId = (options.readRegistryId ?? readWslDistroRegistryIdShared)(name).catch(() => null)
  // No starting-distro stage: the Add boots a cold distro and says so before this; holding one never boots it.
  const first = await holdWslDistroWithContext(name, target, conn, holder, options)
  const { connectState, launchIdentity } = first
  let context = first.context
  const hints = wslRoandConnectStateHints(connectState, context.activationRecord)
  const slot = managedRoandSlot(context, ROAND_MANAGED_REMOTE_PORT, signal)
  const recovery = await recoverInterruptedRoandActivation(slot, connectState ?? undefined)
  if (recovery.outcome === 'pending' || recovery.outcome === 'refused') {
    throw new Error(recovery.reason)
  }
  if (recovery.outcome === 'recovered') {
    context = { ...context, activationRecord: await readRoandActivationRecord(slot) }
  }
  // Adopt unrecorded roand before deploy/wake or its instance lock blocks launch.
  const adoption = await adoptUnrecordedWslRoand(
    slot,
    context.activationRecord,
    undefined,
    hints.instanceLock(context.activationRecord)
  )
  if (adoption.outcome === 'adopted') {
    context = { ...context, activationRecord: adoption.record }
  }
  await refuseUninstalled(name, options, holder, launchIdentity, context)
  options.onStage?.('installing-server')
  const localRoandDir = await materializeRoandArtifact(context.serverTarget, {
    signal,
    trustVerificationRecord: true,
    ...(options.templateDir ? { templateDir: options.templateDir } : {})
  })
  const appVersion = getAppEnvironment().getVersion()
  const candidateVersion = readLocalFullVersion(localRoandDir)
  ownBuildVersion = candidateVersion
  const failureHost = { kind: 'wsl', id: target.id } as const
  const intent = options.intent ?? 'connect'
  const admit = (record: RoandActivationRecord, admitIntent: RoandUpdateIntent) =>
    admitWslRoandLaunch(
      {
        slot,
        record,
        candidateVersion,
        appVersion,
        host: failureHost,
        intent: admitIntent,
        moveRunning: isWslMoveUnderwayOnHost(userDataPath(), name)
      },
      name,
      readyLaunch
    )
  const admitted = await admit(context.activationRecord, intent)
  if ('outcome' in admitted) {
    return admitted
  }
  context = { ...context, activationRecord: admitted }
  const incumbentVersion = context.activationRecord.active
  // Only version changes need incumbent census; same-version connects deploy as no-ops.
  const incumbent: WslRoandIncumbent | null =
    incumbentVersion && incumbentVersion !== candidateVersion
      ? await (options.readIncumbent ?? readWslRoandIncumbent)({
          context,
          slot,
          paired: options.pairedOffer ?? null,
          candidateVersion
        })
      : null
  const deployOnce = (extra: Partial<RoandDeployOptions>) =>
    deployRoand({
      ...slot,
      conn,
      localRoandDir,
      target: context.serverTarget,
      ...wslRoandDeployPolicy(context, appVersion, intent, options.pastLiveTerminals),
      ...(incumbent
        ? {
            census: incumbent.census,
            recountCensus: incumbent.recount,
            releaseIncumbentAdmission: incumbent.releaseAdmission
          }
        : {}),
      appVersion,
      recordedNodeRuntimeProbe: true,
      localWslHost: true,
      nodeRuntimeDownload: WSL_NODE_RUNTIME_DOWNLOAD_BUDGET,
      onInstallLockWait: options.onInstallLockWait,
      ...extra
    }).catch((error: unknown) => {
      if (!signal?.aborted) {
        recordWslRoandUpdateFailure(failureHost, incumbentVersion, {
          code: 'roand_update_failed',
          reason: errorMessage(error)
        })
      }
      throw error
    })
  const { deployed, woken } = await deployWslRoandWithOneFence(
    slot,
    deployOnce,
    hints.deployPreRead(context.activationRecord)
  )
  if (deployed.outcome === 'installed-not-activated') {
    await removeFailedFreshWslRoandInstall(slot, deployed)
    const failure = wslRoandDeferralFailure(deployed)
    recordWslRoandUpdateFailure(failureHost, incumbentVersion, failure)
    const restored =
      incumbentVersion && failure ? await readRestoredWslRoandRecord(slot, incumbentVersion) : null
    if (restored) {
      // After rollback proof, serve the restored incumbent on this connect too.
      const retried = await admit(restored, 'connect')
      if ('outcome' in retried) {
        return retried
      }
    }
    const deferredUpdate = await wslRoandDeferredUpdate(slot, deployed, appVersion, {
      version: incumbentVersion,
      census: incumbent?.census
    })
    // Live-terminal deferrals keep the incumbent serving until Update/Force.
    if (
      incumbentVersion &&
      incumbent?.readiness &&
      isWaitingRoandUpdateDeferral(deployed.code) &&
      // Another client may have activated since census; refuse stale incumbent assumptions.
      (await readRoandActivationRecord(slot)).active === incumbentVersion
    ) {
      const serving = {
        fullVersion: incumbentVersion,
        readiness: incumbent.readiness
      }
      await pruneSupersededRoandCandidates(slot, context.serverTarget, deployed.fullVersion)
      return { ...(await readyLaunch(serving)), deferredUpdate }
    }
    return { outcome: 'deferred', distro: name, ...deferredUpdate }
  }
  clearRoandUpdateFailedThisLaunch(failureHost)
  options.onStage?.('connecting')
  // A holder, not a let: control flow would not see the probe closure set it.
  const launch: { mode: WslRoandLaunchMode } = { mode: 'unknown' }
  const probe = async () => {
    const answer = await probeWslActiveRoand(context, localRoandDir, deployed.fullVersion, signal)
    probed = { fullVersion: deployed.fullVersion, pid: answer.pid }
    launch.mode = answer.launch
    return answer.readiness
  }
  let notWslHost: WslHostDeferredUpdate | null = null
  let readiness: ServeReadiness
  if (deployed.outcome === 'already-active') {
    // A stopped distro ended the active slot with it; the one-fence deploy already woke it.
    await (woken ? null : wakeAlreadyActiveRoand(slot))
    // Why once more: on a distro still booting, the roand the wake saw serving can exit before
    // the probe; that is a stopped slot to start, not a failed connect.
    readiness = await probe().catch(async (error: unknown) => {
      if (!(error instanceof RoandActiveReadinessError) || error.verdict !== 'exited') {
        throw error
      }
      // A `wsl --shutdown` during a no-boot connect must not be undone by this second wake.
      if (options.requireRunning && !(await options.requireRunning())) {
        throw new WslDistroNotRunningError(name)
      }
      await wakeAlreadyActiveRoand(slot)
      return probe()
    })
    // Started without the WSL host marker (#43632): restart it as one when no terminal or chat runs.
    if (launch.mode === 'other') {
      const relaunch = await relaunchAsWslHost({
        environmentId: target.id,
        context,
        slot,
        fullVersion: deployed.fullVersion,
        paired: options.pairedOffer ?? null,
        moveRunning: isWslMoveUnderwayOnHost(userDataPath(), name),
        readIncumbent: options.readIncumbent,
        reprobe: async () => ({ readiness: await probe(), launch: launch.mode })
      })
      if (!relaunch.ready) {
        return { outcome: 'deferred', distro: name, ...relaunch.deferredUpdate }
      }
      readiness = relaunch.readiness ?? readiness
      notWslHost = relaunch.deferredUpdate
    }
  } else {
    readiness = await probe()
  }
  await pruneWslRoandVersionsUntilClean(target.id, {
    slot,
    serverTarget: context.serverTarget,
    activeVersion: deployed.fullVersion,
    readiness
  })
  const ready = await readyLaunch({ fullVersion: deployed.fullVersion, readiness })
  return notWslHost ? { ...ready, deferredUpdate: notWslHost } : ready

  async function readyLaunch(serving: {
    fullVersion: string
    readiness: ServeReadiness
  }): Promise<Extract<WslRoandLaunch, { outcome: 'ready' }>> {
    // The serving probe already read it; an admission that serves an incumbent did not.
    const pid =
      probed?.fullVersion === serving.fullVersion
        ? probed.pid
        : await readWslRoandPid(context, serving.fullVersion, signal)
    return {
      outcome: 'ready',
      distro: name,
      distroId: await distroId,
      port: roandBoundPort(serving.readiness) ?? ROAND_MANAGED_REMOTE_PORT,
      fullVersion: serving.fullVersion,
      pid,
      readiness: serving.readiness,
      ...launchIdentity,
      ...(adoption.outcome === 'adopted'
        ? { adoptedInstance: { version: adoption.version, pid: adoption.pid } }
        : {})
    }
  }
}
