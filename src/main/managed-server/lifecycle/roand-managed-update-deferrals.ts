import type { RoandManagedDeferral } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type { RoandActivationRecord } from '../activation/roand-activation-record'

type RecordedDeferral = RoandManagedDeferral & { deferredAt: string }

/** Which activation a host is on: a version alone repeats when a host moves away and back. */
export type RoandIncumbent = Pick<RoandActivationRecord, 'active' | 'activatedAt'>

type StoredDeferral = RecordedDeferral & {
  /** The host's activation when the deferral was recorded. */
  incumbentAtDeferral: RoandIncumbent
}

const deferrals = new Map<string, StoredDeferral>()

export function recordManagedRoandUpdateDeferral(
  environmentId: string,
  deferral: RoandManagedDeferral,
  incumbent: RoandIncumbent,
  now = new Date()
): void {
  deferrals.set(environmentId, {
    ...deferral,
    deferredAt: now.toISOString(),
    incumbentAtDeferral: { active: incumbent.active, activatedAt: incumbent.activatedAt }
  })
}

export function clearManagedRoandUpdateDeferral(environmentId: string): void {
  deferrals.delete(environmentId)
}

/** Forget a deferral once the host's activation moves, since it described a host state that is gone
 *  (builds of one release differ only by an unorderable content hash, #38400), or once its candidate
 *  is the build the host runs, since nothing is left to update. */
export function currentManagedRoandUpdateDeferral(
  environmentId: string,
  incumbent: RoandIncumbent
): RecordedDeferral | null {
  const stored = deferrals.get(environmentId)
  if (!stored) {
    return null
  }
  const { incumbentAtDeferral, ...deferral } = stored
  if (
    incumbent.active === deferral.candidateVersion ||
    incumbentAtDeferral.active !== incumbent.active ||
    incumbentAtDeferral.activatedAt !== incumbent.activatedAt
  ) {
    clearManagedRoandUpdateDeferral(environmentId)
    return null
  }
  return deferral
}
