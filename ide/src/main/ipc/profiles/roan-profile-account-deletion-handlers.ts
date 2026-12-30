import { ipcMain } from 'electron'
import type {
  AccountDeletionPreviewResult,
  AccountDeletionStartResult
} from '../../../shared/roan-profiles/account-deletion'
import type { RoanAccountService } from '../../roan-profiles/roan-account-service'
import type { IpcHandleRegistrar } from '../lazy-ipc-handle-group'
import { isFullTrustUIRendererMainFrame } from '../ui'

function accountDeletionEmailFromUnknown(args: unknown): string {
  if (typeof args !== 'object' || args === null || !('email' in args)) {
    return ''
  }
  return typeof args.email === 'string' ? args.email.trim() : ''
}

export function registerRoanProfileAccountDeletionHandlers(
  roanAccount: Pick<
    RoanAccountService,
    'getAuthStatus' | 'accountDeletionPreview' | 'accountDeletionStart'
  >,
  ipc: IpcHandleRegistrar = ipcMain
): void {
  ipc.handle(
    'roanProfiles:accountDeletionPreview',
    async (event): Promise<AccountDeletionPreviewResult> => {
      if (!isFullTrustUIRendererMainFrame(event)) {
        return { status: 'failed', error: 'unauthorized_sender' }
      }
      return roanAccount.accountDeletionPreview()
    }
  )

  ipc.handle(
    'roanProfiles:accountDeletionStart',
    async (event, rawArgs: unknown): Promise<AccountDeletionStartResult> => {
      if (!isFullTrustUIRendererMainFrame(event)) {
        return {
          status: 'failed',
          error: 'unauthorized_sender',
          errorCode: 'unauthorized_sender'
        }
      }
      const submittedEmail = accountDeletionEmailFromUnknown(rawArgs)
      if (!submittedEmail) {
        return { status: 'failed', error: 'email_mismatch', errorCode: 'email_mismatch' }
      }
      // Bind deletion start to the signed-in account's own address and userId.
      const cloud = roanAccount.getAuthStatus().cloud
      const signedInEmail = cloud?.email?.trim()
      const expectedUserId = cloud?.userId?.trim()
      if (!signedInEmail || !expectedUserId) {
        return { status: 'failed', error: 'reconnect_required', errorCode: 'reconnect_required' }
      }
      if (submittedEmail.toLowerCase() !== signedInEmail.toLowerCase()) {
        return { status: 'failed', error: 'email_mismatch', errorCode: 'email_mismatch' }
      }
      return roanAccount.accountDeletionStart(signedInEmail, expectedUserId)
    }
  )
}
