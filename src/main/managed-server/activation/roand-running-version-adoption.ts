/** Pair with an already-running foreign build before considering update; an unpaired first deploy cannot census its terminals. */
import type { ServeReadiness } from '../../server/serve-readiness'
import type { RoandManagedDeferral } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { roandActivationFenceRefusal } from './roand-activation-fence-hold'
import { RoandActiveReadinessError, probeActiveRoandReadiness } from './roand-active-readiness'
import type { RoandActivationRecord } from './roand-activation-record'
import { readRoandActivationRecord } from './roand-activation-record-store'
import { wakeStoppedManagedRoand } from '../lifecycle/roand-managed-wake'
import { resolveRoandSlotIdentity, type RoandSlotOptions } from './roand-recovery-slot'

export type RoandRunningAdoption = {
  version: string
  readiness: ServeReadiness
  /** Reads the adopted slot's readiness again, e.g. after it rebinds its port. */
  reprobe: () => Promise<ServeReadiness>
}

/** No foreign activation returns null for normal deploy. A held peer fence defers: deploying without pairing would only fail census (#28833). */
export async function adoptRunningRoandVersion(
  slot: RoandSlotOptions,
  record: RoandActivationRecord,
  localVersion: string,
  retryClearedFence = true
): Promise<RoandRunningAdoption | RoandManagedDeferral | null> {
  if (!record.active || record.active === localVersion) {
    return null
  }
  // Wake only on proven server exit; idle stops leave daemon terminals alive.
  const wake = await wakeStoppedManagedRoand(slot)
  switch (wake.outcome) {
    // Another desktop stopped it meanwhile; the deploy's own gates decide.
    case 'not-activated':
      return null
    case 'fenced': {
      // E.g. another desktop starting it after a reboot; a later connect pairs with it.
      const { cleared, ...refusal } = await roandActivationFenceRefusal(slot, 'server start')
      if (cleared && retryClearedFence) {
        return adoptRunningRoandVersion(slot, record, localVersion, false)
      }
      return { outcome: 'deferred', candidateVersion: localVersion, ...refusal, forceable: false }
    }
    case 'unverifiable':
      throw new RoandActiveReadinessError(
        'unverifiable',
        `ROAN IDE ${record.active} runs this host's server, but its process state is unverifiable, ` +
          'so it was left as it is. Try connecting again.'
      )
    case 'recovery-refused':
      throw new Error(wake.reason)
    case 'serving':
    case 'started':
      break
  }
  // Re-read activation because wake follows peer changes to the current record.
  const active = (await readRoandActivationRecord(slot)).active
  if (!active || active === localVersion) {
    return null
  }
  const identity = await resolveRoandSlotIdentity(slot, active)
  const reprobe = () =>
    probeActiveRoandReadiness(
      { ...slot, remoteInstallDir: identity.remoteDir },
      { buildHash: identity.buildHash, fullVersion: identity.version }
    )
  return { version: active, readiness: await reprobe(), reprobe }
}
