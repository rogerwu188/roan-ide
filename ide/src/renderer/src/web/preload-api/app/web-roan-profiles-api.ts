import type { PreloadApi } from '../../../../../preload/api-types'
import {
  DEFAULT_LOCAL_ROAN_PROFILE_ID,
  createDefaultLocalRoanProfile
} from '../../../../../shared/roan-profiles/roan-profiles'
import { noopUnsubscribe } from '../web-storage'

export function createWebRoanProfilesApi(): Partial<PreloadApi> {
  const webRoanProfileAuthStatus = () =>
    Promise.resolve({
      activeProfileId: DEFAULT_LOCAL_ROAN_PROFILE_ID,
      configured: false,
      state: 'unconfigured' as const,
      persistence: 'none' as const,
      setupMessage: 'ROAN IDE Cloud sign-in is not available in the browser fallback.'
    })
  return {
    roanProfiles: {
      list: () =>
        Promise.resolve({
          activeProfileId: DEFAULT_LOCAL_ROAN_PROFILE_ID,
          profiles: [createDefaultLocalRoanProfile(0)],
          multiProfileUi: false
        }),
      authStatus: webRoanProfileAuthStatus,
      onAuthStatusChanged: () => noopUnsubscribe,
      onSignInProgressChanged: () => noopUnsubscribe,
      createLocal: () =>
        Promise.resolve({
          activeProfileId: DEFAULT_LOCAL_ROAN_PROFILE_ID,
          profiles: [createDefaultLocalRoanProfile(0)],
          profile: createDefaultLocalRoanProfile(0)
        }),
      createCloudLinked: async () => ({
        status: 'unconfigured',
        auth: await webRoanProfileAuthStatus()
      }),
      switchProfile: () => Promise.resolve({ status: 'already-active' }),
      transferProject: (args) =>
        Promise.resolve({
          status: 'duplicate-target',
          sourceProfileId: args.sourceProfileId,
          targetProfileId: args.targetProfileId,
          sourceRepoId: args.repoId,
          duplicateRepoId: args.repoId
        }),
      findProjectProfiles: async () => ({ projects: [] }),
      connectCurrent: async () => ({
        status: 'unconfigured',
        auth: await webRoanProfileAuthStatus()
      }),
      signInProgress: async () => null,
      cancelSignIn: async () => {},
      refreshAuth: async () => ({
        status: 'unconfigured',
        auth: await webRoanProfileAuthStatus()
      }),
      signOutCurrent: async () => ({
        status: 'signed-out',
        auth: await webRoanProfileAuthStatus(),
        activeProfileId: DEFAULT_LOCAL_ROAN_PROFILE_ID,
        profiles: [createDefaultLocalRoanProfile(0)]
      }),
      selectOrg: async () => ({
        status: 'unconfigured',
        auth: await webRoanProfileAuthStatus()
      }),
      openCloudConsole: async () => ({ status: 'unconfigured' }),
      accountDeletionPreview: async () => ({ status: 'unconfigured' }),
      accountDeletionStart: async () => ({
        status: 'failed',
        error: '',
        errorCode: 'unconfigured'
      })
    }
  }
}
