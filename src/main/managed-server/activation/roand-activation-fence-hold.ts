/** Retry live fences later, clear abandoned bare fences, and require recovery for interrupted journaled state. */
import {
  roandActivationFenceExists,
  withStaleRoandActivationRecoveryLock,
  type RoandActivationLockOptions
} from './roand-activation-lock'
import { readRoandActivationTransaction } from './roand-activation-transaction-store'
import { roandActivationFenceLockDir } from './roand-activation-transaction'
import { isRelayInstallLockStale } from '../install/remote-install-lock'
import { findExitedOwnLockToken } from './roand-exited-own-lock'
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'

export const ROAND_ACTIVATION_FENCE_BUSY_CODE = 'roand_activation_fence_busy'
const ROAND_ACTIVATION_RECOVERY_REQUIRED_CODE = 'roand_activation_recovery_required'

type RoandActivationFenceRefusal = {
  code: string
  reason: string
  /** Bare stale fence cleared; the caller may retry immediately. */
  cleared?: true
}

export async function roandActivationFenceRefusal(
  options: RoandActivationLockOptions,
  attempt: string
): Promise<RoandActivationFenceRefusal> {
  const lockDir = roandActivationFenceLockDir(options.host, options.remoteHome)
  const journal = (await readRoandActivationTransaction(options).catch(() => null)) !== null
  const baseDir = roandRemoteBaseDir(options.host, options.remoteHome)
  const stale =
    (await findExitedOwnLockToken(options, lockDir, { baseDir, guardsStateMutation: true })) !==
      null || (await isRelayInstallLockStale(options.conn, lockDir, options.host))
  if (stale && !journal && (await clearAbandonedFence(options))) {
    return {
      code: ROAND_ACTIVATION_FENCE_BUSY_CODE,
      reason: `An abandoned fence held this host and was cleared; the ${attempt} is retried.`,
      cleared: true
    }
  }
  const stuck = stale || (journal && !(await roandActivationFenceExists(options).catch(() => true)))
  return stuck
    ? {
        code: ROAND_ACTIVATION_RECOVERY_REQUIRED_CODE,
        reason: `An interrupted update or stop holds this host, so the ${attempt} did not start. Recover it first.`
      }
    : {
        code: ROAND_ACTIVATION_FENCE_BUSY_CODE,
        reason: `Another run is changing this host’s ROAN IDE server, so the ${attempt} did not start. It is retried on a later connect.`
      }
}

/** Drop a stale fence only after rechecking under takeover that no journal appeared. */
async function clearAbandonedFence(options: RoandActivationLockOptions): Promise<boolean> {
  try {
    return await withStaleRoandActivationRecoveryLock(options, async (lock) => {
      if (await readRoandActivationTransaction(options)) {
        lock.retain()
        return false
      }
      return true
    })
  } catch {
    // Failed takeover leaves the fence intact for normal refusal classification.
    return false
  }
}
