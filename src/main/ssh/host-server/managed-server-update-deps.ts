import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import type { ManagedServerUpdateDeps } from './managed-server-update-check'
import { autoUpdateManagedRoandEnvironment } from '../../managed-server/lifecycle/roand-managed-auto-update'
import { requireManagedRoandTargetStore } from '../../managed-server/lifecycle/roand-managed-runtime-context'
import {
  roandUpdateFailedThisLaunch,
  recordRoandUpdateFailedThisLaunch
} from '../../managed-server/lifecycle/roand-managed-update-failure-memory'

export function managedServerUpdateDeps(userDataPath: string): ManagedServerUpdateDeps {
  const registry = requireManagedRoandTargetStore()
  const appVersion = getAppEnvironment().getVersion()
  return {
    autoUpdate: async (environmentId, options) =>
      await autoUpdateManagedRoandEnvironment(userDataPath, {
        environmentId,
        appVersion,
        ...options
      }),
    // Re-read the store: caller snapshots may predate an overlapping check's failure.
    recordedUpdateFailure: (target) => {
      const failure = (registry.getTarget(target.id) ?? target).managedServerUpdateFailure
      return failure?.appVersion === appVersion ? failure.reason : null
    },
    // Only attempted failures suppress retry; keep launch-only state out of peer-published SshTarget.
    failedThisLaunch: (target) => roandUpdateFailedThisLaunch({ kind: 'ssh', id: target.id }),
    recordUpdateFailure: (target, reason) => {
      recordRoandUpdateFailedThisLaunch(
        { kind: 'ssh', id: target.id },
        { code: 'roand_update_failed', reason }
      )
      registry.updateTarget(target.id, { managedServerUpdateFailure: { reason, appVersion } })
    },
    clearUpdateFailure: (target) => {
      registry.updateTarget(target.id, { managedServerUpdateFailure: undefined })
    }
  }
}
