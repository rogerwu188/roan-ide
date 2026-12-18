import { ipcMain } from 'electron'
import type { IpcHandleRegistrar } from '../../lazy-ipc-handle-group'
import type {
  RoandManagedConversionResult,
  RoandManagedPendingMigrationRow
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import { listPendingManagedRoandMigrations } from '../../../managed-server/lifecycle/roand-managed-migration-status'
import { convertSshTargetToManagedRoand } from '../../../managed-server/lifecycle/roand-runtime-conversion'
import { conversionCollaborators } from '../../../managed-server/lifecycle/roand-runtime-conversion-wiring'
import { requiredString } from './roand-runtime-lifecycle-handlers'

export function registerRoandRuntimeConversionHandlers(
  getUserDataPath: () => string,
  ipc: IpcHandleRegistrar = ipcMain
): void {
  ipc.handle(
    'runtimeEnvironments:convertSshHostToManagedRoand',
    (
      _event,
      args: { sshTargetId: string; name: string }
    ): Promise<RoandManagedConversionResult> => {
      return convertSshTargetToManagedRoand(getUserDataPath(), {
        sshTargetId: requiredString(args?.sshTargetId, 'SSH target'),
        name: requiredString(args?.name, 'Server name'),
        ...conversionCollaborators()
      })
    }
  )
  ipc.handle(
    'runtimeEnvironments:listPendingRoandMigrations',
    (): RoandManagedPendingMigrationRow[] => listPendingManagedRoandMigrations(getUserDataPath())
  )
}
