import type { StateCreator } from 'zustand'
import { toast } from 'sonner'
import { translate } from '@/i18n/i18n'
import { hostCopyCodeText } from '@/lib/host-copy/host-copy-text'
import { readIpcErrorDetail } from '@/runtime/errors/ipc-error'
import type {
  ConnectCurrentRoanProfileResult,
  CreateCloudLinkedRoanProfileResult,
  RefreshCurrentRoanProfileAuthResult,
  SelectRoanProfileOrgResult,
  SignOutCurrentRoanProfileResult
} from '../../../../../shared/roan-profiles/roan-profiles'
import type { AppState } from '../../types'

export const SIGN_IN_FAILED_TOAST_ID = 'roan-sign-in-failed'

function showSignInFailedToast(description: string): void {
  toast.error(
    translate('auto.store.slices.roan.profiles.33290e88ed', 'Failed to connect profile'),
    {
      id: SIGN_IN_FAILED_TOAST_ID,
      // Why: it lands while the person is still in the browser, so it waits for them.
      duration: Infinity,
      description
    }
  )
}

export type RoanProfilesAuthActions = {
  createCloudLinkedRoanProfile: (args: {
    orgId?: string
    name?: string
  }) => Promise<CreateCloudLinkedRoanProfileResult | null>
  connectCurrentRoanProfile: () => Promise<ConnectCurrentRoanProfileResult | null>
  refreshCurrentRoanProfileAuth: () => Promise<RefreshCurrentRoanProfileAuthResult | null>
  signOutCurrentRoanProfile: (options?: {
    suppressSuccessToast?: boolean
  }) => Promise<SignOutCurrentRoanProfileResult | null>
  selectRoanProfileOrg: (orgId: string) => Promise<SelectRoanProfileOrgResult | null>
}

export const createRoanProfilesAuthActions: StateCreator<
  AppState,
  [],
  [],
  RoanProfilesAuthActions
> = (set, get) => {
  let nextConnectAttempt = 0
  let appliedConnectAttempt = 0

  return {
    createCloudLinkedRoanProfile: async (args) => {
      try {
        const result = await window.api.roanProfiles.createCloudLinked(args)
        set({
          roanProfileAuthStatus: result.auth,
          ...(result.status === 'created'
            ? {
                activeRoanProfileId: result.activeProfileId,
                roanProfiles: result.profiles
              }
            : {})
        })
        if (result.status === 'created') {
          toast.success(
            translate('auto.store.slices.roan.profiles.319d7cf39b', 'Cloud profile created')
          )
        } else if (result.status === 'reconnect-required') {
          toast.error(
            translate('auto.store.slices.roan.profiles.d6e764e7db', 'Reconnect this profile')
          )
        } else if (result.status === 'failed') {
          toast.error(
            translate(
              'auto.store.slices.roan.profiles.f0c9e11a6d',
              'Failed to create cloud profile'
            ),
            { description: result.error }
          )
        }
        return result
      } catch (err) {
        console.error('Failed to create ROAN IDE cloud profile:', err)
        toast.error(
          translate('auto.store.slices.roan.profiles.f0c9e11a6d', 'Failed to create cloud profile'),
          {
            description: readIpcErrorDetail(err) ?? String(err)
          }
        )
        return null
      }
    },

    connectCurrentRoanProfile: async () => {
      const attempt = ++nextConnectAttempt
      try {
        // Pending PKCE must not block retry; newer linked waits supersede older callbacks.
        const result = await window.api.roanProfiles.connectCurrent()
        if (attempt < appliedConnectAttempt) {
          return result
        }
        // Why: a new failure updates the toast in place; dismissing first can swallow it mid-exit.
        // A superseded attempt's late result must not clear a newer attempt's failure.
        if (attempt === nextConnectAttempt && result.status !== 'failed') {
          toast.dismiss(SIGN_IN_FAILED_TOAST_ID)
        }
        const alreadyConnected = get().roanProfileAuthStatus?.state === 'connected'
        set({
          roanProfileAuthStatus: result.auth,
          ...(result.status === 'connected'
            ? {
                activeRoanProfileId: result.activeProfileId,
                roanProfiles: result.profiles
              }
            : {})
        })
        if (result.status === 'connected') {
          appliedConnectAttempt = attempt
          if (!alreadyConnected) {
            toast.success(
              translate('auto.store.slices.roan.profiles.9fcb07a796', 'Profile connected')
            )
          }
        } else if (result.status === 'unconfigured') {
          toast.error(
            translate(
              'auto.store.slices.roan.profiles.8b8fa73174',
              'ROAN IDE Cloud sign-in is not configured'
            ),
            {
              description: result.auth.setupMessage
            }
          )
        } else if (result.status === 'timed-out' && !alreadyConnected) {
          toast.error(
            translate('auto.store.slices.roan.profiles.signInTimedOut', 'Sign-in timed out')
          )
        } else if (
          result.status === 'failed' &&
          !alreadyConnected &&
          result.auth.state !== 'connected'
        ) {
          showSignInFailedToast(
            hostCopyCodeText(result.errorCode, translate, result.errorParams) ?? result.error
          )
        }
        return result
      } catch (err) {
        console.error('Failed to connect ROAN IDE profile:', err)
        if (
          attempt >= appliedConnectAttempt &&
          get().roanProfileAuthStatus?.state !== 'connected'
        ) {
          showSignInFailedToast(readIpcErrorDetail(err) ?? String(err))
        }
        return null
      }
    },

    refreshCurrentRoanProfileAuth: async () => {
      try {
        const result = await window.api.roanProfiles.refreshAuth()
        set({
          roanProfileAuthStatus: result.auth,
          ...(result.status === 'refreshed'
            ? {
                activeRoanProfileId: result.activeProfileId,
                roanProfiles: result.profiles
              }
            : {})
        })
        if (result.status === 'reconnect-required') {
          toast.error(
            translate('auto.store.slices.roan.profiles.d6e764e7db', 'Reconnect this profile')
          )
        } else if (result.status === 'failed') {
          toast.error(
            translate(
              'auto.store.slices.roan.profiles.2f6c78a039',
              'Failed to refresh profile auth'
            ),
            { description: result.error }
          )
        }
        return result
      } catch (err) {
        console.error('Failed to refresh ROAN IDE profile auth:', err)
        toast.error(
          translate('auto.store.slices.roan.profiles.2f6c78a039', 'Failed to refresh profile auth'),
          {
            description: readIpcErrorDetail(err) ?? String(err)
          }
        )
        return null
      }
    },

    signOutCurrentRoanProfile: async (options) => {
      nextConnectAttempt += 1
      appliedConnectAttempt = nextConnectAttempt
      toast.dismiss(SIGN_IN_FAILED_TOAST_ID)
      try {
        const result = await window.api.roanProfiles.signOutCurrent()
        set({
          activeRoanProfileId: result.activeProfileId,
          roanProfiles: result.profiles,
          roanProfileAuthStatus: result.auth
        })
        if (!options?.suppressSuccessToast && result.auth.state !== 'connected') {
          toast.success(
            translate('auto.store.slices.roan.profiles.a37b5e6d37', 'Signed out of ROAN IDE')
          )
        }
        return result
      } catch (err) {
        console.error('Failed to sign out of ROAN IDE profile:', err)
        toast.error(translate('auto.store.slices.roan.profiles.83600521e7', 'Failed to sign out'), {
          description: readIpcErrorDetail(err) ?? String(err)
        })
        return null
      }
    },

    selectRoanProfileOrg: async (orgId) => {
      try {
        const result = await window.api.roanProfiles.selectOrg({ orgId })
        set({
          roanProfileAuthStatus: result.auth,
          ...(result.status === 'selected'
            ? {
                activeRoanProfileId: result.activeProfileId,
                roanProfiles: result.profiles
              }
            : {})
        })
        if (result.status === 'reconnect-required') {
          toast.error(
            translate('auto.store.slices.roan.profiles.d6e764e7db', 'Reconnect this profile')
          )
        } else if (result.status === 'failed') {
          toast.error(
            translate(
              'auto.store.slices.roan.profiles.76deec8f58',
              'Failed to switch organization'
            ),
            { description: result.error }
          )
        }
        return result
      } catch (err) {
        console.error('Failed to switch ROAN IDE profile org:', err)
        toast.error(
          translate('auto.store.slices.roan.profiles.76deec8f58', 'Failed to switch organization'),
          {
            description: readIpcErrorDetail(err) ?? String(err)
          }
        )
        return null
      }
    }
  }
}
