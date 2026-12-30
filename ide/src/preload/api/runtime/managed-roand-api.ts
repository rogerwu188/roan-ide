/** Managed roand servers over SSH; desktop-only, so web clients leave it undefined. */
import { ipcRenderer } from 'electron'
import type {
  RoandDeltaMovePreview,
  RoandDeltaMoveResult,
  RoandManagedCancelStopResult,
  RoandManagedConversionResult,
  RoandManagedDeployResult,
  RoandManagedForgetResult,
  RoandManagedPastLiveTerminals,
  RoandManagedPendingMigrationRow,
  RoandManagedRecoveryResult,
  RoandManagedRestartResult,
  RoandManagedStaleLockReclaimRequest,
  RoandManagedStaleLockReclaimResult,
  RoandManagedRollbackResult,
  RoandManagedRuntimeStatus,
  RoandManagedStopResult
} from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type { PublicKnownRuntimeEnvironment } from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import type {
  RuntimeSshAccessLinkRequest,
  RuntimeSshAccessUnlinkRequest
} from '../../../shared/remote-runtime/host-catalog/runtime-ssh-access'

export type ManagedRoandPreloadApi = {
  deploy: (args: {
    name: string
    sshTargetId: string
    force?: boolean
  }) => Promise<RoandManagedDeployResult>
  getStatus: (args: { selector: string }) => Promise<RoandManagedRuntimeStatus>
  update: (args: {
    selector: string
    force?: boolean
    pastLiveTerminals?: RoandManagedPastLiveTerminals
  }) => Promise<RoandManagedDeployResult>
  rollback: (args: { selector: string }) => Promise<RoandManagedRollbackResult>
  recover: (args: {
    selector: string
    /** Restore the snapshot over state a rejected build changed; see ROAND_RECOVERY_CHANGED_STATE_CODE. */
    acceptChangedState?: boolean
  }) => Promise<RoandManagedRecoveryResult>
  /** Restarts from this client's SSH session; refused while terminals run. */
  restart: (args: { selector: string }) => Promise<RoandManagedRestartResult>
  /** Without `yes`, only reports whether the host's instance lock may be cleared. */
  reclaimStaleLock: (
    args: { selector: string } & RoandManagedStaleLockReclaimRequest
  ) => Promise<RoandManagedStaleLockReclaimResult>
  stop: (args: { selector: string }) => Promise<RoandManagedStopResult>
  cancelStop: (args: { selector: string }) => Promise<RoandManagedCancelStopResult>
  forget: (args: { selector: string }) => Promise<RoandManagedForgetResult>
  linkSshAccess: (args: RuntimeSshAccessLinkRequest) => Promise<PublicKnownRuntimeEnvironment>
  unlinkSshAccess: (args: RuntimeSshAccessUnlinkRequest) => Promise<PublicKnownRuntimeEnvironment>
  convertSshHost: (args: {
    sshTargetId: string
    name: string
  }) => Promise<RoandManagedConversionResult>
  listPendingMigrations: () => Promise<RoandManagedPendingMigrationRow[]>
  previewDeltaMove: (args: { sshTargetId: string }) => Promise<RoandDeltaMovePreview>
  moveDelta: (args: { sshTargetId: string }) => Promise<RoandDeltaMoveResult>
  keepServerVersion: (args: { sshTargetId: string }) => Promise<void>
  /** "Move anyway": the next connect leaves what can't move on this desktop. */
  allowMoveLeavingBehind: (args: { sshTargetId: string }) => Promise<void>
}

export const managedRoandApi: ManagedRoandPreloadApi = {
  deploy: (args) => ipcRenderer.invoke('runtimeEnvironments:deployRoand', args),
  getStatus: (args) => ipcRenderer.invoke('runtimeEnvironments:getRoandStatus', args),
  update: (args) => ipcRenderer.invoke('runtimeEnvironments:updateRoand', args),
  rollback: (args) => ipcRenderer.invoke('runtimeEnvironments:rollbackRoand', args),
  recover: (args) => ipcRenderer.invoke('runtimeEnvironments:recoverRoand', args),
  restart: (args) => ipcRenderer.invoke('runtimeEnvironments:restartRoand', args),
  reclaimStaleLock: (args) => ipcRenderer.invoke('runtimeEnvironments:reclaimRoandStaleLock', args),
  stop: (args) => ipcRenderer.invoke('runtimeEnvironments:stopRoand', args),
  cancelStop: (args) => ipcRenderer.invoke('runtimeEnvironments:cancelRoandStop', args),
  forget: (args) => ipcRenderer.invoke('runtimeEnvironments:forgetRoand', args),
  linkSshAccess: (args) => ipcRenderer.invoke('runtimeEnvironments:linkSshAccess', args),
  unlinkSshAccess: (args) => ipcRenderer.invoke('runtimeEnvironments:unlinkSshAccess', args),
  convertSshHost: (args) =>
    ipcRenderer.invoke('runtimeEnvironments:convertSshHostToManagedRoand', args),
  listPendingMigrations: () => ipcRenderer.invoke('runtimeEnvironments:listPendingRoandMigrations'),
  previewDeltaMove: (args) => ipcRenderer.invoke('runtimeEnvironments:previewRoandDeltaMove', args),
  moveDelta: (args) => ipcRenderer.invoke('runtimeEnvironments:moveRoandDelta', args),
  keepServerVersion: (args) =>
    ipcRenderer.invoke('runtimeEnvironments:keepRoandServerVersion', args),
  allowMoveLeavingBehind: (args) =>
    ipcRenderer.invoke('runtimeEnvironments:allowRoandMoveLeavingBehind', args)
}
