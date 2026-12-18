import { ipcMain } from 'electron'
import type { IpcHandleRegistrar } from '../../lazy-ipc-handle-group'
import type { RoandManagedRuntimeStatus } from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { createManagedRoandEnvironment } from '../../../managed-server/lifecycle/roand-runtime-deployment'
import { getManagedRoandRuntimeStatus } from '../../../managed-server/lifecycle/roand-runtime-status'

export function registerRoandRuntimeLifecycleHandlers(
  options: {
    getUserDataPath: () => string
  },
  ipc: IpcHandleRegistrar = ipcMain
): void {
  ipc.handle(
    'runtimeEnvironments:deployRoand',
    async (_event, args: { name: string; sshTargetId: string; force?: boolean }) =>
      createManagedRoandEnvironment(options.getUserDataPath(), {
        name: requiredString(args?.name, 'Server name'),
        sshTargetId: requiredString(args?.sshTargetId, 'SSH target'),
        force: args?.force === true
      })
  )
  ipc.handle(
    'runtimeEnvironments:getRoandStatus',
    (_event, args: { selector: string }): Promise<RoandManagedRuntimeStatus> =>
      getManagedRoandRuntimeStatus(
        options.getUserDataPath(),
        requiredString(args?.selector, 'Server')
      )
  )
}

export function requiredString(value: unknown, label: string): string {
  if (typeof value !== 'string' || !value.trim()) {
    throw new Error(`${label} is required.`)
  }
  return value.trim()
}
