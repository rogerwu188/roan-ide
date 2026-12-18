import {
  cancelManagedRoandStop,
  forgetManagedRoandEnvironment,
  forgetRedundantManagedRoandEnvironment,
  stopManagedRoandEnvironment
} from '../../../managed-server/lifecycle/roand-runtime-decommission'
import { getManagedRoandRuntimeStatus } from '../../../managed-server/lifecycle/roand-runtime-status'
import { recoverManagedRoandEnvironment } from '../../../managed-server/lifecycle/roand-managed-recovery'
import { rollbackManagedRoandEnvironment } from '../../../managed-server/lifecycle/roand-managed-rollback'
import { updateManagedRoandEnvironment } from '../../../managed-server/lifecycle/roand-runtime-maintenance'
import { getRoandSshDeployment } from '../../../../shared/remote-runtime/host-catalog/runtime-environments'
import { resolveEnvironment } from '../../../../shared/remote-runtime/host-store/runtime-environment-store'
import type {
  RoandManagedRestartResult,
  RoandManagedStaleLockReclaimRequest,
  RoandManagedStaleLockReclaimResult
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { restartManagedRoandEnvironment } from '../../../managed-server/lifecycle/roand-managed-launch-session'
import { forgetManagedRoandAutomaticFailures } from '../../../managed-server/lifecycle/roand-managed-tunnel'
import { runManagedRoandStaleLockReclaim } from '../../../managed-server/lifecycle/roand-managed-stale-lock-reclaim'
import { clearLaunchSessionNote } from './runtime-environment-managed-tunnel'
import { forgetLaunchSessionVerdict } from '../../ssh/ssh-host-launch-session-note'
import {
  liftUserHoldsForServerAction,
  resumeRuntimeEnvironmentStatus
} from '../../ssh/ssh-host-user-disconnect'
import { releaseUnlinkedHostTransport } from '../../ssh/ssh-session-teardown'
import { forgetWslHostEnvironment } from '../../wsl/wsl-host-forget'
import type { ManagedServerActions } from '../../../runtime/hosts/management/managed-server-actions-registry'
import {
  retireRemovedRuntimeEnvironment,
  type RemovedServerStore
} from '../catalog/runtime-environment-removal-cleanup'

export type ManagedRoandActionOptions = {
  getUserDataPath: () => string
  getActiveEnvironmentId: () => string | null | undefined
  invalidateTransport: (environmentId: string) => Promise<void> | void
  clearHostServerNotes: (sshTargetId: string, environmentId: string) => void
  clearHostServerStatus: (sshTargetId: string) => void
  store: RemovedServerStore
}

export function createManagedRoandActions(
  options: ManagedRoandActionOptions
): ManagedServerActions {
  const userDataPath = options.getUserDataPath
  const unlinkPolicy = {
    isActiveEnvironment: (environmentId: string) =>
      options.getActiveEnvironmentId() === environmentId,
    retireLocalState: (environmentId: string) =>
      retireRemovedRuntimeEnvironment(
        environmentId,
        options.invalidateTransport,
        options.store,
        userDataPath()
      ),
    releaseHostTransport: releaseUnlinkedHostTransport
  }
  return {
    status: (selector, options) =>
      getManagedRoandRuntimeStatus(userDataPath(), selector, undefined, options),
    update: (selector, force, pastLiveTerminals, endInProcessTerminals) =>
      asExplicitServerAction(userDataPath(), selector, async () => {
        const result = await updateManagedRoandEnvironment(userDataPath(), {
          selector,
          force,
          ...(pastLiveTerminals ? { pastLiveTerminals } : {}),
          ...(endInProcessTerminals === true ? { endInProcessTerminals } : {})
        })
        if (result.outcome === 'updated') {
          await options.invalidateTransport(result.environment.id)
        }
        if (result.outcome !== 'deferred') {
          const targetId = getRoandSshDeployment(result.environment)?.sshTargetId
          if (targetId) {
            options.clearHostServerNotes(targetId, result.environment.id)
          }
        }
        return result
      }),
    rollback: (selector) =>
      asExplicitServerAction(userDataPath(), selector, async () => {
        const result = await rollbackManagedRoandEnvironment(userDataPath(), { selector })
        if (result.outcome === 'rolled-back') {
          await options.invalidateTransport(result.environment.id)
        }
        return result
      }),
    recover: (selector, acceptChangedState) =>
      asExplicitServerAction(userDataPath(), selector, async () => {
        const result = await recoverManagedRoandEnvironment(userDataPath(), {
          selector,
          acceptChangedState: acceptChangedState === true
        })
        if (result.outcome === 'recovered' && result.activeVersion) {
          await options.invalidateTransport(result.environment.id)
        }
        return result
      }),
    stop: async (selector) => {
      const result = await stopManagedRoandEnvironment(userDataPath(), { selector }, unlinkPolicy)
      if (result.outcome === 'unlinked') {
        options.clearHostServerStatus(result.sshTargetId)
      }
      return result
    },
    cancelStop: async (selector) => await cancelManagedRoandStop(userDataPath(), { selector }),
    forget: async (selector) => {
      const wslHost = await forgetWslHostEnvironment(userDataPath(), selector, unlinkPolicy)
      if (wslHost) {
        return wslHost
      }
      const result = await forgetManagedRoandEnvironment(userDataPath(), { selector }, unlinkPolicy)
      if (result.outcome === 'forgotten' && result.sshTargetId) {
        options.clearHostServerStatus(result.sshTargetId)
      }
      return result
    },
    forgetRedundant: async (selector) => {
      const result = await forgetRedundantManagedRoandEnvironment(
        userDataPath(),
        { selector },
        unlinkPolicy
      )
      if (result.outcome === 'forgotten' && result.sshTargetId) {
        options.clearHostServerStatus(result.sshTargetId)
      }
      return result
    }
  }
}

export async function restartManagedRoand(
  options: ManagedRoandActionOptions,
  selector: string
): Promise<RoandManagedRestartResult> {
  return asExplicitServerAction(options.getUserDataPath(), selector, async () => {
    const result = await restartManagedRoandEnvironment(options.getUserDataPath(), selector)
    if (result.outcome === 'restarted') {
      await reconnectRestartedManagedRoand(options, result.environmentId)
    }
    return result
  })
}

export async function reclaimManagedRoandStaleLock(
  options: ManagedRoandActionOptions,
  selector: string,
  request: RoandManagedStaleLockReclaimRequest
): Promise<RoandManagedStaleLockReclaimResult> {
  const result = await runManagedRoandStaleLockReclaim(options.getUserDataPath(), selector, request)
  // Reconnect also replaces stale-lock feedback when no process had started.
  if (result.status === 'reclaimed') {
    await reconnectRestartedManagedRoand(options, result.environmentId)
  }
  return result
}

async function reconnectRestartedManagedRoand(
  options: ManagedRoandActionOptions,
  environmentId: string
): Promise<void> {
  await options.invalidateTransport(environmentId)
  const environment = await resolveEnvironment(options.getUserDataPath(), environmentId)
  const targetId = getRoandSshDeployment(environment)?.sshTargetId
  if (targetId) {
    options.clearHostServerNotes(targetId, environmentId)
    forgetLaunchSessionVerdict(targetId)
    clearLaunchSessionNote(targetId, environmentId)
  }
}

/** A user's Update, Rollback, Recover or Restart is a Connect: it re-arms automatic starts and lifts a Disconnect. */
async function asExplicitServerAction<T>(
  userDataPath: string,
  selector: string,
  action: () => Promise<T>
): Promise<T> {
  let lifted: string[] = []
  try {
    const environment = await resolveEnvironment(userDataPath, selector)
    forgetManagedRoandAutomaticFailures(userDataPath, environment.id)
    lifted = await liftUserHoldsForServerAction(environment)
  } catch {
    // An unknown selector fails in the action itself with its own error.
  }
  try {
    // `action` includes its transport invalidation, so resumed status never probes the old transport.
    return await action()
  } finally {
    await resumeLiftedStatus(lifted)
  }
}

async function resumeLiftedStatus(environmentIds: readonly string[]): Promise<void> {
  try {
    await resumeRuntimeEnvironmentStatus(environmentIds)
  } catch (error) {
    // A server removed during the action has no status to resume; keep the action's own result.
    console.warn('[managed-roand] Could not resume status after an explicit action:', error)
  }
}
