import { redactRuntimeEnvironment } from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import type { RoandManagedRecoveryResult } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { recoverInterruptedRoandActivation } from '../activation/roand-activation-recovery'
import { managedRoandSlot, resolveLinkedRoandContext } from './roand-managed-runtime-context'

import { refreshMaintainedRoandPairing } from './roand-maintenance-pairing-refresh'
import type { LifecycleArgs } from './roand-managed-lifecycle'
import { withManagedRoandLifecycle, followLaunchedServerPort } from './roand-managed-lifecycle'

export async function recoverManagedRoandEnvironment(
  userDataPath: string,
  args: LifecycleArgs & { acceptChangedState?: boolean }
): Promise<RoandManagedRecoveryResult> {
  return await withManagedRoandLifecycle(
    userDataPath,
    args.selector,
    async ({ environment, deployment }) => {
      const context = await resolveLinkedRoandContext(environment, deployment, args.signal)
      const result = await recoverInterruptedRoandActivation({
        ...managedRoandSlot(context, deployment.remotePort, args.signal),
        acceptChangedState: args.acceptChangedState === true
      })
      if (result.outcome !== 'recovered') {
        return result
      }
      const updated = result.readiness
        ? await refreshMaintainedRoandPairing(userDataPath, environment.id, result.readiness)
        : environment
      if (result.activeVersion) {
        await followLaunchedServerPort(userDataPath, environment.id)
      }
      return {
        outcome: 'recovered',
        resolution: result.resolution,
        activeVersion: result.activeVersion,
        environment: redactRuntimeEnvironment(updated)
      }
    }
  )
}
