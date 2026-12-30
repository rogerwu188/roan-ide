import type {
  AccountDeletionPreviewResult,
  AccountDeletionStartArgs,
  AccountDeletionStartResult
} from '../../../shared/roan-profiles/account-deletion'
import type {
  RoanCloudSignInProgress,
  ConnectCurrentRoanProfileResult,
  CreateCloudLinkedRoanProfileArgs,
  CreateCloudLinkedRoanProfileResult,
  CreateLocalRoanProfileArgs,
  CreateLocalRoanProfileResult,
  FindRoanProfileProjectsByPathArgs,
  FindRoanProfileProjectsByPathResult,
  RoanProfileAuthStatus,
  RoanProfileListResult,
  RefreshCurrentRoanProfileAuthResult,
  SelectRoanProfileOrgArgs,
  SelectRoanProfileOrgResult,
  SignOutCurrentRoanProfileResult,
  SwitchRoanProfileArgs,
  SwitchRoanProfileResult,
  TransferRoanProfileProjectArgs,
  TransferRoanProfileProjectResult
} from '../../../shared/roan-profiles/roan-profiles'
import type {
  RoanCloudConsoleOpenArgs,
  RoanCloudConsoleOpenResult
} from '../../../shared/roan-cloud-console'

export type RoanProfileApi = {
  /** True when main detected an OS managed policy at birth, before async authStatus resolves. */
  initialManagedDevice?: boolean
  list: () => Promise<RoanProfileListResult>
  authStatus: () => Promise<RoanProfileAuthStatus>
  /** Fires when main changed the stored auth status on its own (e.g. a revoked session). */
  onAuthStatusChanged: (callback: () => void) => () => void
  createLocal: (args?: CreateLocalRoanProfileArgs) => Promise<CreateLocalRoanProfileResult>
  createCloudLinked: (
    args?: CreateCloudLinkedRoanProfileArgs
  ) => Promise<CreateCloudLinkedRoanProfileResult>
  switchProfile: (args: SwitchRoanProfileArgs) => Promise<SwitchRoanProfileResult>
  transferProject: (
    args: TransferRoanProfileProjectArgs
  ) => Promise<TransferRoanProfileProjectResult>
  findProjectProfiles: (
    args: FindRoanProfileProjectsByPathArgs
  ) => Promise<FindRoanProfileProjectsByPathResult>
  connectCurrent: () => Promise<ConnectCurrentRoanProfileResult>
  signInProgress: () => Promise<RoanCloudSignInProgress | null>
  onSignInProgressChanged: (
    callback: (progress: RoanCloudSignInProgress | null) => void
  ) => () => void
  cancelSignIn: () => Promise<void>
  refreshAuth: () => Promise<RefreshCurrentRoanProfileAuthResult>
  signOutCurrent: () => Promise<SignOutCurrentRoanProfileResult>
  selectOrg: (args: SelectRoanProfileOrgArgs) => Promise<SelectRoanProfileOrgResult>
  /** Opens a web console page in the system browser, signed in when auth issues a ticket. */
  openCloudConsole: (args: RoanCloudConsoleOpenArgs) => Promise<RoanCloudConsoleOpenResult>
  accountDeletionPreview: () => Promise<AccountDeletionPreviewResult>
  accountDeletionStart: (args: AccountDeletionStartArgs) => Promise<AccountDeletionStartResult>
}
