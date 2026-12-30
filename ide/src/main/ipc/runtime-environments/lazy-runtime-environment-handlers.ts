import { ipcMain } from 'electron'
import type { Store } from '../../persistence/loading-store/store'
import {
  registerManagedServerActions,
  type ManagedServerActions
} from '../../runtime/hosts/management/managed-server-actions-registry'
import { registerLazyIpcHandleGroup } from '../lazy-ipc-handle-group'
import { clearPublishedManagedServer } from '../ssh/ssh-renderer-broadcast'

export type LazyRuntimeEnvironmentHandlersOptions = {
  store: Store
  getUserDataPath: () => string
  invalidateTransport: (environmentId: string) => Promise<void>
}

function createLazyManagedServerActions(
  options: LazyRuntimeEnvironmentHandlersOptions
): ManagedServerActions {
  let cached: Promise<ManagedServerActions> | null = null
  const load = (): Promise<ManagedServerActions> => {
    if (!cached) {
      cached = Promise.all([
        import('./managed-roand/managed-roand-actions'),
        import('./managed-roand/runtime-environment-managed-tunnel')
      ])
        .then(([{ createManagedRoandActions }, { clearManagedServerNotes }]) =>
          createManagedRoandActions({
            getUserDataPath: options.getUserDataPath,
            getActiveEnvironmentId: () => options.store.getSettings().activeRuntimeEnvironmentId,
            invalidateTransport: options.invalidateTransport,
            clearHostServerStatus: clearPublishedManagedServer,
            clearHostServerNotes: clearManagedServerNotes,
            store: options.store
          })
        )
        .catch((error) => {
          cached = null
          throw error
        })
    }
    return cached
  }
  return {
    status: async (selector, options) => (await load()).status(selector, options),
    update: async (selector, force, pastLiveTerminals, endInProcessTerminals) =>
      (await load()).update(selector, force, pastLiveTerminals, endInProcessTerminals),
    rollback: async (selector) => (await load()).rollback(selector),
    recover: async (selector, acceptChangedState) =>
      (await load()).recover(selector, acceptChangedState),
    stop: async (selector) => (await load()).stop(selector),
    cancelStop: async (selector) => (await load()).cancelStop(selector),
    forget: async (selector) => (await load()).forget(selector),
    forgetRedundant: async (selector) => (await load()).forgetRedundant(selector)
  }
}

export function registerLazyRuntimeEnvironmentHandlers(
  options: LazyRuntimeEnvironmentHandlersOptions
): void {
  const { store, getUserDataPath, invalidateTransport } = options

  registerLazyIpcHandleGroup(
    [
      'runtimeEnvironments:prepareBrowserClientHostPlacement',
      'runtimeEnvironments:browserClientHostViewer'
    ],
    async (ipc) => {
      const { registerRuntimeEnvironmentBrowserClientHostHandler } =
        await import('./browser-hosting/runtime-environment-browser-client-host-handler')
      registerRuntimeEnvironmentBrowserClientHostHandler(
        {
          getUserDataPath,
          getSettings: () => store.getSettings()
        },
        ipc
      )
    }
  )

  ipcMain.removeHandler('runtimeEnvironments:retryConnectionsNow')
  registerLazyIpcHandleGroup(['runtimeEnvironments:retryConnectionsNow'], async (ipc) => {
    const { registerRuntimeEnvironmentRecoveryHandler } =
      await import('./connectivity/runtime-environment-recovery-handler')
    registerRuntimeEnvironmentRecoveryHandler(ipc)
  })

  registerLazyIpcHandleGroup(['runtimeEnvironments:repairFromPairingCode'], async (ipc) => {
    const { registerRuntimeEnvironmentRepairHandler } =
      await import('./pairing/runtime-environment-repair-handler')
    registerRuntimeEnvironmentRepairHandler({ getUserDataPath, invalidateTransport }, ipc)
  })

  registerLazyIpcHandleGroup(
    ['runtimeEnvironments:linkSshAccess', 'runtimeEnvironments:unlinkSshAccess'],
    async (ipc) => {
      const { registerRuntimeSshAccessHandlers } =
        await import('./connectivity/runtime-ssh-access-handlers')
      registerRuntimeSshAccessHandlers({ getUserDataPath, invalidateTransport }, ipc)
    }
  )

  registerLazyIpcHandleGroup(
    ['runtimeEnvironments:deployRoand', 'runtimeEnvironments:getRoandStatus'],
    async (ipc) => {
      const { registerRoandRuntimeLifecycleHandlers } =
        await import('./managed-roand/roand-runtime-lifecycle-handlers')
      registerRoandRuntimeLifecycleHandlers({ getUserDataPath }, ipc)
    }
  )

  registerLazyIpcHandleGroup(
    [
      'runtimeEnvironments:convertSshHostToManagedRoand',
      'runtimeEnvironments:listPendingRoandMigrations'
    ],
    async (ipc) => {
      const { registerRoandRuntimeConversionHandlers } =
        await import('./managed-roand/roand-runtime-conversion-handlers')
      registerRoandRuntimeConversionHandlers(getUserDataPath, ipc)
    }
  )

  registerLazyIpcHandleGroup(
    [
      'runtimeEnvironments:previewRoandDeltaMove',
      'runtimeEnvironments:moveRoandDelta',
      'runtimeEnvironments:keepRoandServerVersion'
    ],
    async (ipc) => {
      const { registerRoandDeltaMoveHandlers } =
        await import('./managed-roand/roand-delta-move-handlers')
      registerRoandDeltaMoveHandlers(getUserDataPath, ipc)
    }
  )

  registerLazyIpcHandleGroup(['runtimeEnvironments:allowRoandMoveLeavingBehind'], async (ipc) => {
    const { registerRoandLeaveBehindHandlers } =
      await import('./managed-roand/roand-leave-behind-handlers')
    registerRoandLeaveBehindHandlers(ipc)
  })

  // CLI runtime RPC uses managedServer actions even before any desktop maintenance IPC fires.
  registerManagedServerActions(createLazyManagedServerActions(options))
  registerLazyIpcHandleGroup(
    [
      'runtimeEnvironments:updateRoand',
      'runtimeEnvironments:rollbackRoand',
      'runtimeEnvironments:recoverRoand',
      'runtimeEnvironments:restartRoand',
      'runtimeEnvironments:reclaimRoandStaleLock',
      'runtimeEnvironments:stopRoand',
      'runtimeEnvironments:cancelRoandStop',
      'runtimeEnvironments:forgetRoand'
    ],
    async (ipc) => {
      const [{ registerRoandRuntimeMaintenanceHandlers }, { clearManagedServerNotes }] =
        await Promise.all([
          import('./managed-roand/roand-runtime-maintenance-handlers'),
          import('./managed-roand/runtime-environment-managed-tunnel')
        ])
      registerRoandRuntimeMaintenanceHandlers(
        {
          getUserDataPath,
          getActiveEnvironmentId: () => store.getSettings().activeRuntimeEnvironmentId,
          invalidateTransport,
          clearHostServerStatus: clearPublishedManagedServer,
          clearHostServerNotes: clearManagedServerNotes,
          store
        },
        ipc
      )
    }
  )
}
