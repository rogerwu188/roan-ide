import { ipcRenderer } from 'electron'
import { subscribeToIpc } from '../subscribe-to-ipc'
import type { PreloadApi } from '../../api-types'
import {
  ROAN_PROFILE_AUTH_STATUS_CHANGED_CHANNEL,
  ROAN_PROFILE_SIGN_IN_PROGRESS_CHANGED_CHANNEL
} from '../../../shared/roan-profiles/roan-profile-channels'
import type {
  RoanCloudSignInProgress,
  RoanProfileListResult,
  SwitchRoanProfileResult,
  TransferRoanProfileProjectResult
} from '../../../shared/roan-profiles/roan-profiles'
import { prepareAndInvokeAppRestart } from '../../renderer/restart/renderer-restart-wiring'
import { awaitBeforeUnloadCheckpoint } from '../../renderer/renderer-runtime'

export const roanProfilesApi = {
  initialManagedDevice: process.argv.includes('--roan-managed-device'),
  list: () => ipcRenderer.invoke('roanProfiles:list'),
  authStatus: () => ipcRenderer.invoke('roanProfiles:authStatus'),
  onAuthStatusChanged: (callback: () => void): (() => void) => {
    const listener = (): void => callback()
    return subscribeToIpc(ROAN_PROFILE_AUTH_STATUS_CHANGED_CHANNEL, listener)
  },
  onSignInProgressChanged: (
    callback: (progress: RoanCloudSignInProgress | null) => void
  ): (() => void) => {
    const listener = (_event: unknown, progress: RoanCloudSignInProgress | null): void =>
      callback(progress)
    return subscribeToIpc(ROAN_PROFILE_SIGN_IN_PROGRESS_CHANGED_CHANNEL, listener)
  },
  createLocal: (args) => ipcRenderer.invoke('roanProfiles:createLocal', args),
  createCloudLinked: (args) => ipcRenderer.invoke('roanProfiles:createCloudLinked', args),
  switchProfile: (args) =>
    prepareAndInvokeAppRestart(
      window,
      (): Promise<SwitchRoanProfileResult> => ipcRenderer.invoke('roanProfiles:switch', args),
      awaitBeforeUnloadCheckpoint,
      (result) => result.status !== 'already-active'
    ),
  transferProject: async (args) => {
    const invoke = (): Promise<TransferRoanProfileProjectResult> =>
      ipcRenderer.invoke('roanProfiles:transferProject', args)
    if (args.mode !== 'move') {
      return invoke()
    }
    const current: RoanProfileListResult = await ipcRenderer.invoke('roanProfiles:list')
    if (args.sourceProfileId !== current.activeProfileId) {
      return invoke()
    }
    return prepareAndInvokeAppRestart(
      window,
      invoke,
      awaitBeforeUnloadCheckpoint,
      (result) => result.status === 'transferred' && result.appExit !== undefined
    )
  },
  findProjectProfiles: (args) => ipcRenderer.invoke('roanProfiles:findProjectProfiles', args),
  connectCurrent: () => ipcRenderer.invoke('roanProfiles:connectCurrent'),
  signInProgress: () => ipcRenderer.invoke('roanProfiles:signInProgress'),
  cancelSignIn: () => ipcRenderer.invoke('roanProfiles:cancelSignIn'),
  refreshAuth: () => ipcRenderer.invoke('roanProfiles:refreshAuth'),
  signOutCurrent: () => ipcRenderer.invoke('roanProfiles:signOutCurrent'),
  selectOrg: (args) => ipcRenderer.invoke('roanProfiles:selectOrg', args),
  openCloudConsole: (args) => ipcRenderer.invoke('roanProfiles:openCloudConsole', args),
  accountDeletionPreview: () => ipcRenderer.invoke('roanProfiles:accountDeletionPreview'),
  accountDeletionStart: (args) => ipcRenderer.invoke('roanProfiles:accountDeletionStart', args)
} satisfies PreloadApi['roanProfiles']
