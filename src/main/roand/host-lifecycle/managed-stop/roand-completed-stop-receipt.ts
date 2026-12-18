import { lstatSync } from 'node:fs'
import { dirname, join } from 'node:path'
import type { z } from 'zod'
import { readNodeFileSyncWithinLimit } from '../../../../shared/file-content/node-bounded-file-reader'
import { writeDurableSecureJsonFile } from '../../../../shared/secure-storage/secure-file'
import { hasErrorCode } from '../../../daemon/endpoint/identity/daemon-process-inspection'
import {
  ROAND_STOP_RECEIPTS_DIRNAME,
  RoandCompletedStopReceiptSchema,
  RoandManagedStopRequestSchema,
  RoandDaemonRetirementRecordSchema,
  roandManagedStopRequestKey,
  type RoandCompletedStopReceipt,
  type RoandDaemonRetirementRecord,
  type RoandManagedStopRequest
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'

const RECEIPT_MAX_BYTES = 64 * 1024

type ReceiptKind = 'completed' | 'retirement' | 'decision'

export function roandStopReceiptPath(request: RoandManagedStopRequest, kind: ReceiptKind): string {
  const { transactionId, instance } = RoandManagedStopRequestSchema.parse(request)
  const suffix = kind === 'completed' ? '' : `.${kind}`
  return join(
    dirname(instance.lockPath),
    ROAND_STOP_RECEIPTS_DIRNAME,
    `${transactionId}${suffix}.json`
  )
}

/** Absent returns null; mismatched request receipts throw. */
export function readRoandStopReceipt<T extends { request: RoandManagedStopRequest }>(
  request: RoandManagedStopRequest,
  kind: ReceiptKind,
  schema: z.ZodType<T>
): T | null {
  const path = roandStopReceiptPath(request, kind)
  try {
    if (!lstatSync(path).isFile()) {
      throw new Error('roand_stop_receipt_unverifiable')
    }
  } catch (error) {
    if (hasErrorCode(error, 'ENOENT')) {
      return null
    }
    throw error
  }
  const receipt = schema.parse(
    JSON.parse(readNodeFileSyncWithinLimit(path, RECEIPT_MAX_BYTES).buffer.toString('utf8'))
  )
  if (roandManagedStopRequestKey(receipt.request) !== roandManagedStopRequestKey(request)) {
    throw new Error('roand_stop_receipt_mismatch')
  }
  return receipt
}

function writeReceipt(request: RoandManagedStopRequest, kind: ReceiptKind, receipt: unknown): void {
  if (!writeDurableSecureJsonFile(roandStopReceiptPath(request, kind), receipt)) {
    throw new Error('roand_stop_receipt_permissions_unconfirmed')
  }
}

export function readRoandCompletedStopReceipt(
  request: RoandManagedStopRequest
): RoandCompletedStopReceipt | null {
  return readRoandStopReceipt(request, 'completed', RoandCompletedStopReceiptSchema)
}

/** Persist only after proven exit and fsync even existing receipts.
 * Missing retirement records remain unverifiable. */
export function persistRoandCompletedStopReceipt(
  request: RoandManagedStopRequest,
  exitedAt: Date
): RoandCompletedStopReceipt {
  const parsed = RoandManagedStopRequestSchema.parse(request)
  const retirement = parsed.retireIdleDaemon
    ? (readRoandDaemonRetirementRecord(parsed)?.retirement ?? 'unverifiable')
    : undefined
  const receipt = readRoandCompletedStopReceipt(parsed) ?? {
    schemaVersion: 1 as const,
    kind: 'roand_managed_stop_completed' as const,
    request: parsed,
    exitedAt: exitedAt.toISOString(),
    ...(retirement ? { retirement } : {})
  }
  writeReceipt(parsed, 'completed', receipt)
  return receipt
}

export function readRoandDaemonRetirementRecord(
  request: RoandManagedStopRequest
): RoandDaemonRetirementRecord | null {
  return readRoandStopReceipt(request, 'retirement', RoandDaemonRetirementRecordSchema)
}

export function persistRoandDaemonRetirementRecord(
  request: RoandManagedStopRequest,
  outcome: Pick<RoandDaemonRetirementRecord, 'retirement' | 'liveSessions' | 'reason'>
): void {
  writeReceipt(request, 'retirement', {
    schemaVersion: 1,
    kind: 'roand_managed_stop_retirement',
    request: RoandManagedStopRequestSchema.parse(request),
    // Name fields explicitly; extra in-process fields would fail the strict schema.
    retirement: outcome.retirement,
    liveSessions: outcome.liveSessions,
    reason: outcome.reason
  })
}
