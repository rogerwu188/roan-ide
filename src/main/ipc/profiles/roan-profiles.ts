import { ipcMain } from 'electron'
import type { Store } from '../../persistence/loading-store/store'
import type {
  RoanCloudSignInProgress,
  RoanProfileAuthStatus,
  RoanProfileListResult
} from '../../../shared/roan-profiles/roan-profiles'
import { getRoanProfileListState } from '../../roan-profiles/profile-index-store'
import { isMultiProfileUiEnabled } from '../../roan-profiles/profile-ui-scope'
import type { RoanAccountService } from '../../roan-profiles/roan-account-service'
import { onRoanCloudSessionInvalidated } from '../../roan-profiles/cloud-session/profile-cloud-session-invalidation'
import {
  broadcastRoanProfileAuthStatusChanged,
  broadcastRoanProfileSignInProgressChanged,
  broadcastTeamPolicyChanges
} from './roan-profile-auth-status-broadcast'
import {
  getRoanCloudSignInProgress,
  onRoanCloudSignInProgressChanged
} from '../../roan-profiles/cloud-auth/profile-cloud-sign-in-progress'
import { registerLazyIpcHandleGroup } from '../lazy-ipc-handle-group'
import type { RegisterRoanProfileHandlersOptions } from './roan-profile-action-handlers'

const ROAN_PROFILE_ACTION_IPC_CHANNELS = [
  'roanProfiles:createLocal',
  'roanProfiles:switch',
  'roanProfiles:transferProject',
  'roanProfiles:findProjectProfiles',
  'roanProfiles:connectCurrent',
  'roanProfiles:cancelSignIn',
  'roanProfiles:createCloudLinked',
  'roanProfiles:refreshAuth',
  'roanProfiles:signOutCurrent',
  'roanProfiles:selectOrg',
  'roanProfiles:openCloudConsole'
] as const

const ROAN_PROFILE_ACCOUNT_DELETION_IPC_CHANNELS = [
  'roanProfiles:accountDeletionPreview',
  'roanProfiles:accountDeletionStart'
] as const

export function registerRoanProfileHandlers(
  store: Store,
  roanAccount: RoanAccountService,
  options: RegisterRoanProfileHandlersOptions = {}
): void {
  ipcMain.handle('roanProfiles:list', (): RoanProfileListResult => ({
    ...getRoanProfileListState(),
    multiProfileUi: isMultiProfileUiEnabled()
  }))

  ipcMain.handle('roanProfiles:authStatus', (): RoanProfileAuthStatus =>
    roanAccount.getAuthStatus()
  )

  ipcMain.handle('roanProfiles:signInProgress', (): RoanCloudSignInProgress | null =>
    getRoanCloudSignInProgress()
  )

  // Push background invalidation; re-entering onAuthMutation would loop into the relay coordinator that just failed.
  onRoanCloudSessionInvalidated(broadcastRoanProfileAuthStatusChanged)
  broadcastTeamPolicyChanges()
  onRoanCloudSignInProgressChanged(broadcastRoanProfileSignInProgressChanged)

  registerLazyIpcHandleGroup(ROAN_PROFILE_ACTION_IPC_CHANNELS, async (ipc) => {
    const { registerRoanProfileActionHandlers } = await import('./roan-profile-action-handlers')
    registerRoanProfileActionHandlers(store, roanAccount, options, ipc)
  })

  registerLazyIpcHandleGroup(ROAN_PROFILE_ACCOUNT_DELETION_IPC_CHANNELS, async (ipc) => {
    const { registerRoanProfileAccountDeletionHandlers } =
      await import('./roan-profile-account-deletion-handlers')
    registerRoanProfileAccountDeletionHandlers(roanAccount, ipc)
  })
}
