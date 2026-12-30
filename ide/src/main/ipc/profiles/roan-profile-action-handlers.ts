import { ipcMain } from 'electron'
import type { Store } from '../../persistence/loading-store/store'
import type {
  CreateLocalRoanProfileArgs,
  CreateLocalRoanProfileResult,
  CreateCloudLinkedRoanProfileArgs,
  CreateCloudLinkedRoanProfileResult,
  FindRoanProfileProjectsByPathArgs,
  FindRoanProfileProjectsByPathResult,
  RoanProfileAppExit,
  RefreshCurrentRoanProfileAuthResult,
  SwitchRoanProfileArgs,
  SwitchRoanProfileResult,
  TransferRoanProfileProjectArgs,
  TransferRoanProfileProjectResult,
  ConnectCurrentRoanProfileResult,
  SelectRoanProfileOrgArgs,
  SelectRoanProfileOrgResult,
  SignOutCurrentRoanProfileResult
} from '../../../shared/roan-profiles/roan-profiles'
import {
  createLocalRoanProfile,
  getRoanProfileListState,
  setActiveRoanProfile
} from '../../roan-profiles/profile-index-store'
import { initializeNewRoanProfileState } from '../../roan-profiles/storage/new-profile-state'
import { getProfileUserDataPath } from '../../roan-profiles/profile-storage-paths'
import { transferRoanProfileProject } from '../../roan-profiles/project-transfer/profile-project-transfer'
import { transferActiveProfileProject } from '../../roan-profiles/project-transfer/profile-active-transfer'
import { findRoanProfileProjectsByPath } from '../../roan-profiles/catalog/profile-project-presence'
import {
  flushActiveProfileBeforeFileMutation,
  flushActiveProfileBeforeRelaunch
} from '../../roan-profiles/storage/profile-persistence-deadline'
import { normalizeExecutionHostId } from '../../../shared/execution-host/execution-host'
import type { RoanAccountService } from '../../roan-profiles/roan-account-service'
import {
  isRoanCloudConsoleSection,
  type RoanCloudConsoleOpenResult
} from '../../../shared/roan-cloud-console'
import { cancelRoanCloudSignIn } from '../../roan-profiles/cloud-auth/profile-cloud-sign-in-progress'
import { isSignInRequiredByManagedPolicy } from '../../roan-profiles/managed-policy/managed-policy-state'
import { profileIdFromArgs } from './roan-profile-id-arg'
import { scheduleProfileRelaunch } from './roan-profile-relaunch'
import { transferProjectArgsFromUnknown } from './roan-profile-project-transfer-args'
import type { IpcHandleRegistrar } from '../lazy-ipc-handle-group'

export type RegisterRoanProfileHandlersOptions = {
  onBeforeRelaunch?: () => void | Promise<void>
  onRelaunchCommitted?: () => void
}

function findProjectsByPathArgsFromUnknown(args: unknown): FindRoanProfileProjectsByPathArgs {
  if (!args || typeof args !== 'object') {
    throw new Error('invalid_roan_profile_project_path')
  }
  const candidate = args as FindRoanProfileProjectsByPathArgs
  const path = typeof candidate.path === 'string' ? candidate.path.trim() : ''
  if (!path) {
    throw new Error('invalid_roan_profile_project_path')
  }
  let executionHostId: FindRoanProfileProjectsByPathArgs['executionHostId'] = null
  if (candidate.executionHostId !== null && candidate.executionHostId !== undefined) {
    if (typeof candidate.executionHostId !== 'string') {
      throw new Error('invalid_roan_profile_project_path')
    }
    executionHostId = normalizeExecutionHostId(candidate.executionHostId)
    if (!executionHostId) {
      throw new Error('invalid_roan_profile_project_path')
    }
  }
  return {
    path,
    connectionId:
      typeof candidate.connectionId === 'string' ? candidate.connectionId.trim() || null : null,
    executionHostId,
    excludeProfileId:
      typeof candidate.excludeProfileId === 'string'
        ? candidate.excludeProfileId.trim() || null
        : null
  }
}

function orgIdFromUnknown(args: unknown): string {
  if (!args || typeof args !== 'object') {
    throw new Error('invalid_roan_profile_org_selection')
  }
  const orgId = (args as SelectRoanProfileOrgArgs).orgId?.trim()
  if (!orgId) {
    throw new Error('invalid_roan_profile_org_selection')
  }
  return orgId
}

function createCloudLinkedProfileArgsFromUnknown(args: unknown): CreateCloudLinkedRoanProfileArgs {
  if (!args || typeof args !== 'object') {
    return {}
  }
  const candidate = args as CreateCloudLinkedRoanProfileArgs
  const orgId = typeof candidate.orgId === 'string' ? candidate.orgId.trim() : undefined
  const name = typeof candidate.name === 'string' ? candidate.name.trim() : undefined
  return {
    ...(orgId ? { orgId } : {}),
    ...(name ? { name } : {})
  }
}

async function runBeforeProfileRelaunch(
  options: RegisterRoanProfileHandlersOptions
): Promise<void> {
  try {
    // The active profile or its writer already changed before this hook.
    options.onRelaunchCommitted?.()
    await options.onBeforeRelaunch?.()
  } catch (error) {
    console.warn(
      '[roan-profiles] Pre-relaunch cleanup failed; continuing profile switch:',
      error instanceof Error ? error.name : typeof error
    )
  }
}

export function registerRoanProfileActionHandlers(
  store: Store,
  roanAccount: RoanAccountService,
  options: RegisterRoanProfileHandlersOptions = {},
  ipc: IpcHandleRegistrar = ipcMain
): void {
  ipc.handle(
    'roanProfiles:createLocal',
    (_event, args?: CreateLocalRoanProfileArgs): CreateLocalRoanProfileResult => {
      if (isSignInRequiredByManagedPolicy()) {
        throw new Error('local_profile_disabled_by_managed_policy')
      }
      const result = createLocalRoanProfile(args)
      initializeNewRoanProfileState(
        result.profile.id,
        store.getSettings().telemetry,
        undefined,
        store.getSettings()
      )
      return result
    }
  )

  ipc.handle(
    'roanProfiles:switch',
    async (event, args: SwitchRoanProfileArgs): Promise<SwitchRoanProfileResult> => {
      const profileId = profileIdFromArgs(args)
      const current = getRoanProfileListState()
      if (profileId === current.activeProfileId) {
        return { status: 'already-active' }
      }
      if (isSignInRequiredByManagedPolicy()) {
        const target = current.profiles.find((profile) => profile.id === profileId)
        if (!target || target.kind === 'local' || !target.cloud) {
          throw new Error('local_profile_disabled_by_managed_policy')
        }
      }

      // Flush the source profile before switching the startup index; keep its writer alive through relaunch cleanup.
      await flushActiveProfileBeforeRelaunch(store)
      setActiveRoanProfile(profileId)
      await runBeforeProfileRelaunch(options)

      return {
        status: scheduleProfileRelaunch('profile-switch', event.sender, 'profile-switched')
      }
    }
  )

  ipc.handle(
    'roanProfiles:transferProject',
    async (
      event,
      rawArgs: TransferRoanProfileProjectArgs
    ): Promise<TransferRoanProfileProjectResult> => {
      const args = transferProjectArgsFromUnknown(rawArgs)
      const current = getRoanProfileListState()
      if (args.targetProfileId === current.activeProfileId) {
        throw new Error('active_target_roan_profile_transfer_requires_relaunch')
      }
      if (args.mode === 'move' && args.sourceProfileId === current.activeProfileId) {
        // Finish transfer before relaunch side effects so validation failure cannot strand the app quitting.
        const result = await transferActiveProfileProject(
          args,
          getProfileUserDataPath(),
          store,
          async () => {
            await runBeforeProfileRelaunch(options)
            scheduleProfileRelaunch('profile-transfer', event.sender)
          }
        )
        if (result.status === 'transferred') {
          await runBeforeProfileRelaunch(options)
          let appExit: RoanProfileAppExit
          try {
            setActiveRoanProfile(args.targetProfileId)
          } finally {
            // The source has already changed and its writer cannot resume.
            appExit = scheduleProfileRelaunch('profile-transfer', event.sender, 'project-moved')
          }
          return { ...result, appExit }
        }
        return result
      }
      if (args.sourceProfileId !== current.activeProfileId) {
        await store.flushPendingOrThrowAsync({ drainToStableGeneration: false })
        return transferRoanProfileProject(args, getProfileUserDataPath())
      }
      const maintenance = await flushActiveProfileBeforeFileMutation(store)
      try {
        return transferRoanProfileProject(args, getProfileUserDataPath())
      } finally {
        await maintenance.resume()
      }
    }
  )

  ipc.handle(
    'roanProfiles:findProjectProfiles',
    (_event, rawArgs: FindRoanProfileProjectsByPathArgs): FindRoanProfileProjectsByPathResult =>
      findRoanProfileProjectsByPath(
        findProjectsByPathArgsFromUnknown(rawArgs),
        getProfileUserDataPath()
      )
  )

  ipc.handle('roanProfiles:connectCurrent', (): Promise<ConnectCurrentRoanProfileResult> =>
    roanAccount.connect()
  )

  ipc.handle('roanProfiles:cancelSignIn', (): void => cancelRoanCloudSignIn())

  ipc.handle(
    'roanProfiles:createCloudLinked',
    async (
      _event,
      rawArgs?: CreateCloudLinkedRoanProfileArgs
    ): Promise<CreateCloudLinkedRoanProfileResult> =>
      roanAccount.createCloudLinked(createCloudLinkedProfileArgsFromUnknown(rawArgs), (profileId) =>
        initializeNewRoanProfileState(
          profileId,
          store.getSettings().telemetry,
          undefined,
          store.getSettings()
        )
      )
  )

  ipc.handle('roanProfiles:refreshAuth', (): Promise<RefreshCurrentRoanProfileAuthResult> =>
    roanAccount.refreshAuth()
  )

  ipc.handle('roanProfiles:signOutCurrent', (): Promise<SignOutCurrentRoanProfileResult> =>
    roanAccount.signOut()
  )

  ipc.handle(
    'roanProfiles:selectOrg',
    async (_event, rawArgs: SelectRoanProfileOrgArgs): Promise<SelectRoanProfileOrgResult> =>
      roanAccount.selectOrg(orgIdFromUnknown(rawArgs))
  )

  ipc.handle(
    'roanProfiles:openCloudConsole',
    async (_event, rawArgs: unknown): Promise<RoanCloudConsoleOpenResult> => {
      const section =
        typeof rawArgs === 'object' && rawArgs !== null && 'section' in rawArgs
          ? rawArgs.section
          : undefined
      if (!isRoanCloudConsoleSection(section)) {
        return { status: 'failed', error: 'invalid_roan_cloud_console_section' }
      }
      return roanAccount.openConsole(section)
    }
  )
}
