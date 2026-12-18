// Exclusive hard links arbitrate stop versus cancel; cancel cannot succeed once dispatch wins.
import { linkSync, rmSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { writeDurableSecureJsonFile } from '../../../../shared/secure-storage/secure-file'
import {
  RoandManagedStopDecisionSchema,
  RoandManagedStopRequestSchema,
  type RoandManagedStopDecision,
  type RoandManagedStopRequest
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { roandStopReceiptPath, readRoandStopReceipt } from './roand-completed-stop-receipt'
import { hasErrorCode } from '../../../daemon/endpoint/identity/daemon-process-inspection'

type RoandManagedStopDecisionValue = RoandManagedStopDecision['decision']

export function readRoandManagedStopDecision(
  request: RoandManagedStopRequest
): RoandManagedStopDecisionValue | null {
  return readRoandStopReceipt(request, 'decision', RoandManagedStopDecisionSchema)?.decision ?? null
}

export function claimRoandManagedStopDecision(
  input: RoandManagedStopRequest,
  decision: RoandManagedStopDecisionValue
): RoandManagedStopDecisionValue
export function claimRoandManagedStopDecision(
  input: RoandManagedStopRequest,
  decision: RoandManagedStopDecisionValue,
  mayClaim: () => boolean
): RoandManagedStopDecisionValue | null
export function claimRoandManagedStopDecision(
  input: RoandManagedStopRequest,
  decision: RoandManagedStopDecisionValue,
  mayClaim?: () => boolean
): RoandManagedStopDecisionValue | null {
  const request = RoandManagedStopRequestSchema.parse(input)
  const path = roandStopReceiptPath(request, 'decision')
  const staged = `${path}.${process.pid}.${randomUUID()}.staged`
  const record: RoandManagedStopDecision = {
    schemaVersion: 1,
    kind: 'roand_managed_stop_decision',
    request,
    decision
  }
  if (!writeDurableSecureJsonFile(staged, record)) {
    rmSync(staged, { force: true })
    throw new Error('roand_managed_stop_decision_permissions_unconfirmed')
  }
  try {
    const canClaim = mayClaim?.() ?? true
    if (canClaim) {
      try {
        linkSync(staged, path)
        return decision
      } catch (error) {
        if (!hasErrorCode(error, 'EEXIST')) {
          throw error
        }
      }
    }
    // Expiration prevents a new claim. A committed decision still owns the stop.
    const standing = readRoandManagedStopDecision(request)
    if (!standing && canClaim) {
      throw new Error('roand_managed_stop_decision_unverifiable')
    }
    return standing
  } finally {
    try {
      rmSync(staged, { force: true })
    } catch (error) {
      console.warn('[roand] could not remove staged managed-stop decision:', error)
    }
  }
}
