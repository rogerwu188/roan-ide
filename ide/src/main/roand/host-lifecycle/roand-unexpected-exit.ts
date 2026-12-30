import { uptime } from 'node:os'
import type { RoandUnexpectedExit } from '../../../shared/remote-runtime/roand-lifecycle/roand-unexpected-exit'
import type { RoandLockRecord } from '../instance-lock/roand-instance-lock-record'

/** A reclaimed roand lock from this boot means that run died; without boot evidence a reboot cannot be ruled out. */
export function reclaimedUnexpectedExit(
  holder: RoandLockRecord,
  self: Pick<RoandLockRecord, 'bootId'>,
  // Linux reads the kernel boot time; elsewhere the OS uptime gives it.
  bootStartedAtMs: number = Date.now() - uptime() * 1000
): RoandUnexpectedExit | null {
  const sameBoot =
    holder.bootId && self.bootId
      ? holder.bootId === self.bootId
      : Date.parse(holder.acquiredAt) >= bootStartedAtMs
  return holder.role !== 'desktop' && sameBoot
    ? { pid: holder.pid, version: holder.version, acquiredAt: holder.acquiredAt }
    : null
}

let previousUnexpectedExit: RoandUnexpectedExit | null = null
let runFailed = false

/** A fatal stop keeps the instance lock, so the next start reports this run as unexpected. */
export function markRoandRunFailed(): void {
  runFailed = true
}

export function roandRunFailed(): boolean {
  return runFailed
}

/** Set once from the startup lock acquisition, before readiness publishes health. */
export function recordRoandPreviousUnexpectedExit(exit: RoandUnexpectedExit | null): void {
  previousUnexpectedExit = exit
}

export function roandPreviousUnexpectedExit(): RoandUnexpectedExit | null {
  return previousUnexpectedExit
}
