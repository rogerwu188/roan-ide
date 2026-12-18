/** Reuse SSH update admission: keep newer, rolled-back or launch-rejected incumbents serving; fenced activation replans before committing. */
import {
  ROAND_HOST_NEWER_DEFERRAL_CODE,
  ROAND_UPDATE_WSL_MOVE_RUNNING_CODE,
  type WslHostDeferredUpdate,
  type WslHostPastLiveTerminals
} from '../../../shared/remote-runtime/wsl-hosts/wsl-host-types'
import { refuseRoandHostDowngrade } from '../../managed-server/activation/roand-host-version-admission'
import type { ServeReadiness } from '../../server/serve-readiness'
import type { RoandActivationRecord } from '../../managed-server/activation/roand-activation-record'
import { readRoandActivationRecord } from '../../managed-server/activation/roand-activation-record-store'
import { readRoandActivationTransaction } from '../../managed-server/activation/roand-activation-transaction-store'
import { isWaitingRoandUpdateDeferral } from '../../managed-server/lifecycle/roand-managed-auto-update'
import {
  managedRoandUpdateForce,
  roandUpdateSkipRefusal,
  planRoandUpdateForIntent,
  type ManagedRoandAutoUpdatePlan,
  type RoandUpdateIntent
} from '../../managed-server/lifecycle/roand-managed-update-decision'
import {
  roandUpdateFailureThisLaunch,
  recordRoandUpdateFailedThisLaunch,
  type RoandUpdateFailure,
  type RoandUpdateFailureHost
} from '../../managed-server/lifecycle/roand-managed-update-failure-memory'
import { ROAND_ACTIVATION_POLICY_REFUSED_CODE } from '../../managed-server/activation/roand-installed-activation'
import {
  roandSlotDir,
  slotProvenStopped,
  type RoandSlotOptions
} from '../../managed-server/activation/roand-recovery-slot'
import { adoptRunningRoandVersion } from '../../managed-server/activation/roand-running-version-adoption'
import type { WslRoandLaunch } from './wsl-roand-launch-contract'
import type { RoandUpdateForce } from '../../managed-server/activation/roand-update-plan'
import {
  isForceableRoandDeferral,
  managedRoandDeployPolicy
} from '../../managed-server/lifecycle/roand-managed-runtime-context'
import type { RoandTerminalCensus } from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'

type WslRoandReadyLaunch = Extract<WslRoandLaunch, { outcome: 'ready' }>

export type WslRoandUpdateAdmission =
  | {
      action: 'serve'
      version: string
      readiness: ServeReadiness
      deferredUpdate: WslHostDeferredUpdate | null
    }
  /** Another run holds the host fence; a later connect adopts or deploys. */
  | { action: 'defer'; deferredUpdate: WslHostDeferredUpdate }
  /** Deploy this app's build on this record. */
  | { action: 'deploy'; record: RoandActivationRecord }

export async function admitWslRoandUpdate(args: {
  slot: RoandSlotOptions
  record: RoandActivationRecord
  candidateVersion: string
  appVersion: string
  host: RoandUpdateFailureHost
  intent: RoandUpdateIntent
  /** A project move to this distro runs here: a redeploy would cut it off, even when forced. */
  moveRunning?: boolean
}): Promise<WslRoandUpdateAdmission> {
  const { record, candidateVersion, appVersion } = args
  const incumbent = record.active
  if (!incumbent) {
    return { action: 'deploy', record }
  }
  const failure = roandUpdateFailureThisLaunch(args.host)
  const plan = planRoandUpdateForIntent(args.intent, {
    record,
    candidateVersion,
    appVersion,
    failedBefore: failure !== null
  })
  const heldForMove = args.moveRunning === true && plan.action === 'update'
  if (!heldForMove && (plan.action !== 'skip' || plan.reason === 'current')) {
    return { action: 'deploy', record }
  }
  const adopted = await adoptRunningRoandVersion(args.slot, record, candidateVersion).catch(
    async (error: unknown) => {
      // An incumbent proven dead and unable to start has nothing to keep serving; deploy re-plans (#52171).
      const dir = (version: string): string => roandSlotDir(args.slot, version)
      const stopped = await slotProvenStopped(args.slot, dir(incumbent), [
        dir(candidateVersion)
      ]).catch(() => false)
      if (!stopped) {
        throw error
      }
      return null
    }
  )
  if (!adopted) {
    // Nothing active any more: deploy on the record the wake read; its fenced admission re-plans.
    return { action: 'deploy', record: await readRoandActivationRecord(args.slot) }
  }
  if ('outcome' in adopted) {
    const { candidateVersion: version, code, reason, forceable } = adopted
    return {
      action: 'defer',
      deferredUpdate: { candidateVersion: version, code, reason, forceable: forceable === true }
    }
  }
  return {
    action: 'serve',
    version: adopted.version,
    readiness: adopted.readiness,
    deferredUpdate:
      adopted.version === candidateVersion
        ? null
        : heldForMove
          ? {
              candidateVersion,
              code: ROAND_UPDATE_WSL_MOVE_RUNNING_CODE,
              reason:
                'A project is moving to this WSL host; its server updates once the move finishes.',
              forceable: false
            }
          : skippedUpdateHint(plan, failure, record, candidateVersion, appVersion)
  }
}

/** The launch an admission ends in, or the record to deploy on. */
export async function admitWslRoandLaunch(
  args: Parameters<typeof admitWslRoandUpdate>[0],
  distro: string,
  readyLaunch: (serving: {
    fullVersion: string
    readiness: ServeReadiness
  }) => Promise<WslRoandReadyLaunch>
): Promise<WslRoandLaunch | RoandActivationRecord> {
  const admission = await admitWslRoandUpdate(args)
  if (admission.action === 'deploy') {
    return admission.record
  }
  if (admission.action === 'defer') {
    return { outcome: 'deferred', distro, ...admission.deferredUpdate }
  }
  const ready = await readyLaunch({
    fullVersion: admission.version,
    readiness: admission.readiness
  })
  return admission.deferredUpdate ? { ...ready, deferredUpdate: admission.deferredUpdate } : ready
}

/** Offer Update/Force for retriable host deferrals; newer hosts get no hint because Update cannot change that refusal. */
function skippedUpdateHint(
  plan: ManagedRoandAutoUpdatePlan,
  failure: RoandUpdateFailure | null,
  record: RoandActivationRecord,
  candidateVersion: string,
  appVersion: string
): WslHostDeferredUpdate | null {
  if (plan.action !== 'skip') {
    return null
  }
  if (plan.reason === 'failed-before' && failure) {
    return { candidateVersion, ...failure, forceable: true }
  }
  const refusal =
    plan.reason === 'rolled-back'
      ? roandUpdateSkipRefusal(plan, record, candidateVersion, appVersion)
      : null
  return refusal
    ? {
        candidateVersion,
        code: ROAND_ACTIVATION_POLICY_REFUSED_CODE,
        reason: refusal,
        forceable: true
      }
    : null
}

/** Do not retry rejected/thrown incumbent updates this launch, matching SSH. Waits/policy refusals never attempted activation and record no failure. */
export function recordWslRoandUpdateFailure(
  host: RoandUpdateFailureHost,
  incumbentVersion: string | null,
  failure: RoandUpdateFailure | null
): void {
  if (incumbentVersion && failure) {
    recordRoandUpdateFailedThisLaunch(host, failure)
  }
}

export function wslRoandDeferralFailure(deployed: {
  code: string
  reason: string
}): RoandUpdateFailure | null {
  return isWaitingRoandUpdateDeferral(deployed.code) ||
    deployed.code === ROAND_ACTIVATION_POLICY_REFUSED_CODE
    ? null
    : { code: deployed.code, reason: deployed.reason }
}

/** A policy refusal over a host a newer ROAN IDE runs gets its own code: an Update cannot pass it. */
export async function wslRoandDeferralCode(
  slot: RoandSlotOptions,
  deployed: { code: string; fullVersion: string },
  appVersion: string
): Promise<string> {
  if (deployed.code !== ROAND_ACTIVATION_POLICY_REFUSED_CODE) {
    return deployed.code
  }
  const record = await readRoandActivationRecord(slot).catch(() => null)
  return record && refuseRoandHostDowngrade(record, deployed.fullVersion, appVersion)
    ? ROAND_HOST_NEWER_DEFERRAL_CODE
    : deployed.code
}

/** The record only once the incumbent is back and no journal awaits recovery; else null. */
export async function readRestoredWslRoandRecord(
  slot: RoandSlotOptions,
  incumbent: string
): Promise<RoandActivationRecord | null> {
  // Unreadable transaction state proves no restoration; preserve the rejection.
  if (await readRoandActivationTransaction(slot).catch(() => true)) {
    return null
  }
  const record = await readRoandActivationRecord(slot).catch(() => null)
  return record?.active === incumbent ? record : null
}

/**
 * Passing live terminals stays an Update (its admission keeps refusing a newer ROAN IDE's host) and
 * passes only a counted census; only a confirmed Update anyway passes an uncounted one, and plain
 * Force defers that back to the confirm.
 */
export function wslRoandDeployForce(
  intent: RoandUpdateIntent,
  pastLiveTerminals: WslHostPastLiveTerminals | undefined
): RoandUpdateForce | undefined {
  if (pastLiveTerminals) {
    return managedRoandUpdateForce({ pastLiveTerminals })
  }
  return intent === 'force' ? 'live-terminals' : undefined
}

/** SSH's deploy policy for this intent, with the force passing live terminals implies. */
export function wslRoandDeployPolicy(
  ...[context, appVersion, intent, pastLiveTerminals]: Parameters<typeof managedRoandDeployPolicy>
): ReturnType<typeof managedRoandDeployPolicy> & { force: RoandUpdateForce | undefined } {
  return {
    ...managedRoandDeployPolicy(context, appVersion, intent, pastLiveTerminals),
    force: wslRoandDeployForce(intent, pastLiveTerminals)
  }
}

/** A deferred deploy as the host row shows it, with whether its census counted no chats. */
export async function wslRoandDeferredUpdate(
  slot: RoandSlotOptions,
  deployed: { code: string; reason: string; fullVersion: string; forceable?: true },
  appVersion: string,
  incumbent: { version: string | null; census: RoandTerminalCensus | undefined }
): Promise<WslHostDeferredUpdate> {
  return {
    candidateVersion: deployed.fullVersion,
    code: await wslRoandDeferralCode(slot, deployed, appVersion),
    reason: deployed.reason,
    incumbentVersion: incumbent.version,
    forceable:
      isForceableRoandDeferral(deployed) || deployed.code === ROAND_ACTIVATION_POLICY_REFUSED_CODE,
    // Only a counted zero lets passing live terminals proceed; older servers report no chat count.
    ...(incumbent.census?.chatSessions === 0 ? { countedNoChats: true as const } : {}),
    ...(incumbent.census?.incumbentStopped ? { incumbentStopped: true as const } : {})
  }
}
