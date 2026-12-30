import { RoandCrashLoopError, wakeManagedRoandUnlessCrashLooping } from './roand-managed-crash-loop'
import { wakeStoppedManagedRoand } from './roand-managed-wake'
import type { RoandSlotOptions } from '../activation/roand-recovery-slot'

/** Already-active deploys launch nothing; wake that slot only on proven exit, including after reboot. Return whether it was started. */
export async function wakeAlreadyActiveRoand(
  options: RoandSlotOptions,
  /** SSH-managed hosts share the crash-loop brake with every other automatic wake. */
  managed?: { environmentId: string; hostLabel: string }
): Promise<boolean> {
  const wake = managed
    ? await wakeManagedRoandUnlessCrashLooping(managed.environmentId, managed.hostLabel, options)
    : await wakeStoppedManagedRoand(options)
  if (wake.outcome === 'crash-loop') {
    throw new RoandCrashLoopError(wake.detail)
  }
  if (wake.outcome === 'recovery-refused') {
    throw new Error(wake.reason)
  }
  return wake.outcome === 'started'
}
