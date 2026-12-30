import type { CopyTranslate } from '../i18n/english-translate'

export function isDispatchError(code: unknown): boolean {
  return code === 'DISPATCH_FORBIDDEN' || code === 'DISPATCH_SESSION'
}

// Only call for service-owned copy. Never walk payloads that may contain user content.
export function serviceText(data: unknown, field: string, locale: string): string {
  if (!data || typeof data !== 'object') {
    return ''
  }
  const record = data as Record<string, unknown>
  const en = record[`${field}_en`]
  if (locale !== 'zh' && locale !== 'zh-Hant' && typeof en === 'string' && en.trim()) {
    return en
  }
  const original = record[field]
  return typeof original === 'string' ? original : ''
}

export function serviceError(code: unknown, t: CopyTranslate): string {
  switch (code) {
    case 'PROJECT_EXISTS':
      return t('roan.errorProjectExists', 'A project with this name already exists')
    case 'PROJECT_LIMIT':
      return t('roan.errorProjectLimit', 'Project limit reached')
    case 'PROJECT_REQUIRED':
      return t('roan.errorProjectRequired', 'Select a project first')
    case 'NOT_FOUND':
      return t('roan.errorNotFound', 'Resource not found')
    case 'NO_USABLE_EXECUTOR':
      return t('roan.errorNoUsableExecutor', 'No executor available')
    case 'TIMEOUT':
      return t('roan.errorTimeout', 'Task timed out')
    case 'BAD_CONTINUATION':
      return t('roan.errorBadContinuation', 'This conversation can’t be resumed')
    case 'FAILED':
      return t('roan.errorFailed', 'Task failed')
    case 'CANCELLED':
      return t('roan.errorCancelled', 'Task canceled')
    case 'ATTACHMENT_NOT_READY':
      return t('roan.errorAttachmentNotReady', 'Attachment isn’t ready')
    case 'PROJECT_BUSY':
      return t('roan.errorProjectBusy', 'Project busy. Try again later.')
    case 'SESSION_CLOSED':
      return t('roan.errorSessionClosed', 'Session closed')
    case 'BAD_REQUEST':
      return t('roan.errorBadRequest', 'Invalid request')
    case 'UNAUTHORIZED':
      return t(
        'roan.invalidOrExpiredPersonalKeySignInAgain',
        'Invalid or expired personal key. Sign in again.'
      )
    case 'NETWORK_ERROR':
      return t(
        'roan.cantReachROANOSCheckYourConnectionOr',
        'Can’t reach ROAN OS. Check your connection or the server URL.'
      )
    case 'PROJECT_FORBIDDEN':
      return t(
        'roan.youCantSendMessagesToThisProjectCheck',
        'You can’t send messages to this project. Check your access.'
      )
    case 'PROJECT_MISMATCH':
      return t(
        'roan.projectDoesntMatchYourPermissionsCheckYourSelection',
        'Project doesn’t match your permissions. Check your selection.'
      )
    case 'PROJECT_DELETED':
    case 'PROJECT_ARCHIVED':
    case 'UNKNOWN_PROJECT':
    case 'BAD_PROJECT':
      return t(
        'roan.projectUnavailableRefreshTheProjectList',
        'Project unavailable. Refresh the project list.'
      )
    case 'CLIENT_PROJECT_UNSET':
      return t('roan.selectAProjectFirst', 'Select a project first')
    case 'BAD_REPO':
      return t(
        'roan.enterAGitHubOwnerNameOrAClone',
        'Enter a GitHub owner/name or a clone URL without credentials'
      )
    case 'EMPTY_PROMPT':
      return t('roan.enterATaskDescription', 'Enter a task description')
    case 'ROAN_NOT_LOGGED_IN':
      return t('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    case 'ROAN_ACCOUNT_CHANGED':
      return t('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    case 'ROAN_ACCOUNT_UNVERIFIED':
      return t(
        'roan.cantVerifyTheCurrentAccountRightNow',
        'Can’t verify the current account right now'
      )
    case 'FORBIDDEN':
    case 'MEMBER_REQUIRED':
    case 'ROLE_REQUIRED':
    case 'NOT_YOUR_TASK':
    case 'ADMIN_ONLY':
      return t(
        'roan.accessDeniedCheckAccountAndProjectPermissions',
        'Access denied. Check account and project permissions.'
      )
    case 'BAD_ADAPTER':
      return t('roan.unsupportedExecutor', 'Unsupported executor')
    case 'BAD_NAME':
      return t(
        'roan.useUpTo32CharactersWithoutSlashesOr',
        'Use up to 32 characters without slashes (/) or line breaks'
      )
    case 'BAD_ATTACHMENTS':
      return t(
        'roan.invalidAttachmentListAddTheAttachmentsAgain',
        'Invalid attachment list. Add the attachments again.'
      )
    case 'TOO_LARGE':
      return t('roan.fileExceedsTheROANOSSizeLimit', 'File exceeds the ROAN OS size limit')
    case 'BAD_DRAFT':
      return t(
        'roan.draftMissingOrAlreadySentAddTheAttachments',
        'Draft missing or already sent. Add the attachments again.'
      )
    case 'ALREADY_SUBMITTED':
      return t(
        'roan.draftAlreadySentAttachmentsCantBeChanged',
        'Draft already sent. Attachments can’t be changed.'
      )
    case 'PRIVATE_ATTACHMENT':
      return t('roan.attachmentBelongsToAnotherAccount', 'Attachment belongs to another account')
    case 'ATTACHMENT_EXPIRED':
      return t(
        'roan.uploadExpiredAddTheAttachmentAgain',
        'Upload expired. Add the attachment again.'
      )
    case 'SIZE_MISMATCH':
      return t('roan.uploadSizeMismatchTryAgain', 'Upload size mismatch. Try again.')
    case 'NOT_UPLOADED':
      return t('roan.uploadNotFoundInStorageTryAgain', 'Upload not found in storage. Try again.')
    case 'STORAGE_NOT_READY':
      return t(
        'roan.attachmentStorageUnavailableTryAgainLater',
        'Attachment storage unavailable. Try again later.'
      )
    case 'STORAGE_UNREACHABLE':
      return t(
        'roan.attachmentStorageUnreachableTryAgainLater',
        'Attachment storage is unreachable. Try again later.'
      )
    case 'MACHINE_OFFLINE':
      return t('roan.offline', 'Offline')
    case 'QUOTA':
    case 'MODEL_LIMIT':
      return t('roan.quotaExhausted560', 'Quota exhausted')
    case 'MODEL_UNAVAILABLE':
      return t('roan.selectedModelUnavailable', 'Selected model unavailable')
    case 'BAD_MODEL':
      return t('roan.invalidModelName', 'Invalid model name')
    case 'BAD_REASONING_EFFORT':
      return t('roan.invalidReasoningEffort', 'Invalid reasoning effort')
    case 'MODEL_ADAPTER_UNKNOWN':
      return t(
        'roan.cantDetermineWhichExecutorSupportsThisModel',
        'Can’t determine which executor supports this model'
      )
    case 'MODEL_ADAPTER_CONFLICT':
      return t('roan.modelAndExecutorDontMatch', 'Model and executor don’t match')
    case 'IDE_CODE_EXPIRED':
      return t(
        'roan.codeExpiredAuthorizeAgainInTheIDE',
        'Code expired. Authorize again in the IDE.'
      )
    case 'IDE_CODE_USED':
      return t(
        'roan.codeAlreadyUsedAuthorizeAgainInTheIDE',
        'Code already used. Authorize again in the IDE.'
      )
    case 'IDE_CODE_INVALID':
      return t('roan.invalidCodeAuthorizeAgain', 'Invalid code. Authorize again.')
    case 'CONNECTOR_OWNER_REQUIRED':
      return t(
        'roan.authorizationFailedThisAccountIsNoLongerA',
        'Authorization failed. This account is no longer a ROAN OS member.'
      )
    default:
      return ''
  }
}
