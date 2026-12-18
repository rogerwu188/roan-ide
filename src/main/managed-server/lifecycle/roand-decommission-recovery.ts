import { writeRoandActivationRecord } from '../activation/roand-activation-record-store'
import type { RoandActivationRecoveryResult } from '../activation/roand-activation-recovery'
import type { RoandDecommissionRecoveryPlan } from './roand-decommission-transaction'
import { recoverFencedRoandStop, settleRoandDecommissionStop } from './roand-decommission-stop'
import {
  roandLivenessProbeCommand,
  roandLivenessProvenExited,
  parseRoandLiveness
} from '../install/roand-remote-launch'
import { execRoandRemote } from '../install/roand-remote-runtime-control'
import {
  ensureRoandSlotServing,
  roandSlotDir,
  resolveRoandSlotIdentity,
  type RoandSlotOptions
} from '../activation/roand-recovery-slot'

/** Only proven exit clears an interrupted decommission journal. */
export async function reconcileRoandDecommission(
  options: RoandSlotOptions,
  plan: RoandDecommissionRecoveryPlan
): Promise<RoandActivationRecoveryResult> {
  if (plan.action === 'keep-serving') {
    const identity = await resolveRoandSlotIdentity(options, plan.version)
    return {
      outcome: 'recovered',
      resolution: 'restored-incumbent',
      activeVersion: plan.version,
      readiness: await ensureRoandSlotServing(options, identity)
    }
  }
  if (plan.action === 'resume-stop') {
    const settlement = await (plan.request.schemaVersion === 2
      ? recoverFencedRoandStop(options, plan.request)
      : settleRoandDecommissionStop(options, plan.request))
    if (settlement.state === 'unsettled') {
      return {
        outcome: 'refused',
        verdict: settlement.verdict,
        code: 'roand_recovery_decommission_unsettled',
        reason: settlement.reason
      }
    }
    if (settlement.state === 'withdrawn') {
      return reconcileRoandDecommission(options, {
        action: 'keep-serving',
        version: plan.request.version
      })
    }
    return reconcileRoandDecommission(options, {
      action: 'confirm-decommissioned',
      version: plan.request.version,
      record: plan.record
    })
  }
  // Live or unanswered slots retain the fence; only proven exit permits commit.
  const liveness = parseRoandLiveness(
    await execRoandRemote(
      options,
      roandLivenessProbeCommand(options.host, roandSlotDir(options, plan.version))
    )
  )
  if (!roandLivenessProvenExited(liveness)) {
    return {
      outcome: 'refused',
      verdict: liveness === 'LIVE' ? 'live' : 'unverifiable',
      code: 'roand_recovery_decommissioned_slot_not_exited',
      reason: `roand ${plan.version} is recorded as stopped but is ${liveness.toLowerCase()}.`
    }
  }
  if (plan.record) {
    await writeRoandActivationRecord(options, plan.record)
  }
  return { outcome: 'recovered', resolution: 'committed', activeVersion: null, readiness: null }
}
