import type { StateCreator } from 'zustand'
import { toast } from 'sonner'
import { translate } from '@/i18n/i18n'
import { readIpcErrorDetail } from '@/runtime/errors/ipc-error'
import type {
  RoanCloudSignInProgress,
  RoanProfileAuthStatus,
  RoanProfileSummary,
  SwitchRoanProfileResult,
  TransferRoanProfileProjectArgs,
  TransferRoanProfileProjectResult
} from '../../../../../shared/roan-profiles/roan-profiles'
import type { AppState } from '../../types'
import {
  createRoanProfilesAuthActions,
  type RoanProfilesAuthActions
} from './roan-profiles-auth-actions'

export type RoanProfilesSlice = RoanProfilesAuthActions & {
  roanProfiles: RoanProfileSummary[]
  activeRoanProfileId: string | null
  roanProfileAuthStatus: RoanProfileAuthStatus | null
  roanProfileAuthStatusError: string | null
  roanProfileAuthStatusLoading: boolean
  roanProfileSignInProgress: RoanCloudSignInProgress | null
  roanProfilesMultiProfileUi: boolean
  roanProfilesLoading: boolean
  roanProfileSwitching: boolean
  fetchRoanProfiles: () => Promise<void>
  fetchRoanProfileAuthStatus: (
    reason?: 'initial' | 'retry' | 'refresh'
  ) => Promise<RoanProfileAuthStatus | null>
  createLocalRoanProfile: (name?: string) => Promise<RoanProfileSummary | null>
  switchRoanProfile: (profileId: string) => Promise<SwitchRoanProfileResult | null>
  transferRoanProfileProject: (
    args: TransferRoanProfileProjectArgs
  ) => Promise<TransferRoanProfileProjectResult | null>
}

function formatAuthStatusError(err: unknown): string {
  return (
    readIpcErrorDetail(err) ??
    translate(
      'auto.store.slices.roan.profiles.authStatusFailed',
      'Could not verify your organization sign-in status.'
    )
  )
}

const createAuthStatusReader: StateCreator<
  AppState,
  [],
  [],
  RoanProfilesSlice['fetchRoanProfileAuthStatus']
> = (set, get) => {
  let pending: Promise<RoanProfileAuthStatus | null> | null = null

  return (reason = 'refresh') => {
    const { roanProfileAuthStatus, roanProfileAuthStatusError } = get()
    if (reason === 'initial' && (roanProfileAuthStatus || roanProfileAuthStatusError)) {
      return Promise.resolve(roanProfileAuthStatus)
    }
    // Gate mounts and retries share a read. An auth-change notification needs a fresh snapshot.
    if (pending && reason !== 'refresh') {
      return pending
    }
    const request = Promise.resolve()
      .then(() => window.api.roanProfiles.authStatus())
      .then((status) => {
        if (pending === request) {
          set({ roanProfileAuthStatus: status, roanProfileAuthStatusError: null })
        }
        return status
      })
      .catch((err: unknown) => {
        if (pending === request) {
          console.error('Failed to fetch ROAN IDE profile auth status:', err)
          set({ roanProfileAuthStatusError: formatAuthStatusError(err) })
        }
        return null
      })
      .finally(() => {
        if (pending === request) {
          pending = null
          set({ roanProfileAuthStatusLoading: false })
        }
      })
    pending = request
    set({ roanProfileAuthStatusLoading: true })
    return request
  }
}

export const createRoanProfilesSlice: StateCreator<AppState, [], [], RoanProfilesSlice> = (
  set,
  get,
  api
) => ({
  roanProfiles: [],
  activeRoanProfileId: null,
  roanProfileAuthStatus: null,
  roanProfileAuthStatusError: null,
  roanProfileAuthStatusLoading: false,
  roanProfileSignInProgress: null,
  roanProfilesMultiProfileUi: false,
  roanProfilesLoading: false,
  roanProfileSwitching: false,

  fetchRoanProfiles: async () => {
    set({ roanProfilesLoading: true })
    try {
      const [state] = await Promise.all([
        window.api.roanProfiles.list(),
        get().fetchRoanProfileAuthStatus('initial')
      ])
      set({
        activeRoanProfileId: state.activeProfileId,
        roanProfiles: state.profiles,
        roanProfilesMultiProfileUi: state.multiProfileUi
      })
    } catch (err) {
      console.error('Failed to fetch ROAN IDE profiles:', err)
    } finally {
      set({ roanProfilesLoading: false })
    }
  },

  fetchRoanProfileAuthStatus: createAuthStatusReader(set, get, api),

  createLocalRoanProfile: async (name) => {
    try {
      const state = await window.api.roanProfiles.createLocal({ name })
      set({
        activeRoanProfileId: state.activeProfileId,
        roanProfiles: state.profiles
      })
      void get().fetchRoanProfileAuthStatus()
      return state.profile
    } catch (err) {
      console.error('Failed to create ROAN IDE profile:', err)
      toast.error(
        translate('auto.store.slices.roan.profiles.612f7f6861', 'Failed to create profile'),
        {
          description: readIpcErrorDetail(err) ?? String(err)
        }
      )
      return null
    }
  },

  ...createRoanProfilesAuthActions(set, get, api),

  switchRoanProfile: async (profileId) => {
    if (!profileId || profileId === get().activeRoanProfileId) {
      return { status: 'already-active' }
    }
    set({ roanProfileSwitching: true })
    try {
      const result = await window.api.roanProfiles.switchProfile({ profileId })
      if (result?.status !== 'relaunching' && result?.status !== 'relaunch-failed') {
        // Only a committed switch locks the switcher; stale already-active answers must unlock it.
        set({ roanProfileSwitching: false })
      }
      return result
    } catch (err) {
      console.error('Failed to switch ROAN IDE profile:', err)
      set({ roanProfileSwitching: false })
      toast.error(
        translate('auto.store.slices.roan.profiles.7d4bc516ee', 'Failed to switch profile'),
        {
          description: readIpcErrorDetail(err) ?? String(err)
        }
      )
      return null
    }
  },

  transferRoanProfileProject: async (args) => {
    try {
      const result = await window.api.roanProfiles.transferProject(args)
      if (result.status === 'duplicate-target') {
        toast.error(
          translate(
            'auto.store.slices.roan.profiles.f518e89aa5',
            'Project already exists in that profile'
          )
        )
      }
      if (result.status === 'transferred' && result.appExit) {
        set({ roanProfileSwitching: true })
      }
      return result
    } catch (err) {
      console.error('Failed to transfer ROAN IDE profile project:', err)
      toast.error(
        translate('auto.store.slices.roan.profiles.f03ae7f27b', 'Failed to transfer project'),
        {
          description: readIpcErrorDetail(err) ?? String(err)
        }
      )
      return null
    }
  }
})
