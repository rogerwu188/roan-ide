import { rmSync } from 'node:fs'
import type {
  RoandManagedStopCancellation,
  RoandManagedStopRequest
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { claimRoandManagedStopDecision } from './roand-managed-stop-decision'
import {
  roandManagedStopRequestPath,
  readRoandManagedStopRequest
} from './roand-managed-stop-request'

/** Dispatched stops cannot be canceled; their completion verdict remains authoritative. */
export function cancelRoandManagedStop(
  request: RoandManagedStopRequest,
  standingCancellation: 'canceled' | null = null
): RoandManagedStopCancellation['outcome'] {
  const outcome = standingCancellation ?? claimRoandManagedStopDecision(request, 'canceled')
  if (outcome === 'canceled') {
    withdrawRoandManagedStopRequest(request)
  }
  return outcome
}

export function withdrawRoandManagedStopRequest(request: RoandManagedStopRequest): void {
  const path = roandManagedStopRequestPath(request.instance)
  try {
    if (readRoandManagedStopRequest(path).transactionId === request.transactionId) {
      rmSync(path, { force: true })
    }
  } catch {
    // The persisted decision fences this transaction even if its request is gone.
  }
}
