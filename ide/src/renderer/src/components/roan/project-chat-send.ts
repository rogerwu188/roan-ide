import { quotaRejection } from '../../../../shared/roan/member-quota'
import { translate } from '@/i18n/i18n'
import { isDispatchError } from '../../../../shared/roan/service-copy'
import { checkoutReady } from './project-chat-recovery'
import { recent, type DraftSession, type Snapshot } from './project-chat-session'
import type { ChatApi, SentMessage } from './project-chat'
import { validAddition } from './project-chat-additions'
import type { RoanSubmitResult, RoanSubmitInput } from '../../../../shared/roan/types'
function submissionFailure(
  parent: string | null,
  result: RoanSubmitResult
): Pick<Snapshot, 'error' | 'blockedTurn' | 'quotaRefusal'> {
  const { status, errorCode: code } = result
  const failure = (message: string) => ({
    error: `${message} ${translate('roan.draftSaved', 'Draft saved.')}`
  })
  if (!result.ok) {
    const quota = quotaRejection(result)
    if (quota) {
      return { error: quota, quotaRefusal: quota }
    }
    if (isDispatchError(code) && result.errorMsg) {
      return failure(result.errorMsg)
    }
    if (code === 'ROAN_ACCOUNT_CHANGED') {
      return failure(
        translate(
          'roan.accountChangedCheckWhichAccountOwnsThisDraft',
          'Account changed. Check which account owns this draft.'
        )
      )
    }
    if (code === 'ROAN_ACCOUNT_UNVERIFIED') {
      return failure(
        translate(
          'roan.cantVerifyYourAccountTryAgainLater',
          'Can’t verify your account. Try again later.'
        )
      )
    }
    if (code === 'ROAN_NOT_LOGGED_IN' || status === 401) {
      return failure(
        translate(
          'roan.authenticationFailedCheckYourAccount',
          'Authentication failed. Check your account.'
        )
      )
    }
    if (code === 'PROJECT_FORBIDDEN') {
      return failure(
        translate(
          'roan.youCantSendMessagesToThisProjectCheck',
          'You can’t send messages to this project. Check your access.'
        )
      )
    }
    if (code === 'PROJECT_MISMATCH') {
      return failure(
        translate(
          'roan.projectDoesntMatchYourPermissionsCheckYourSelection',
          'Project doesn’t match your permissions. Check your selection.'
        )
      )
    }
    if (code === 'UNKNOWN_PROJECT' || code === 'PROJECT_DELETED' || code === 'PROJECT_ARCHIVED') {
      return failure(
        translate(
          'roan.projectUnavailableRefreshTheProjectList',
          'Project unavailable. Refresh the project list.'
        )
      )
    }
    // A scoped NOT_FOUND deliberately hides whether the caller owns the parent.
    if (
      parent &&
      ((status === 404 && (code === 'NOT_FOUND' || code === 'UNKNOWN_SESSION')) ||
        (status === 403 && code === 'PRIVATE_SESSION') ||
        (status === 400 && code === 'BAD_CONTINUATION') ||
        (status === 409 &&
          ['SESSION_CLOSED', 'SESSION_UNAVAILABLE', 'SESSION_SCOPE'].includes(code ?? '')))
    ) {
      return {
        blockedTurn: true,
        error: translate(
          'roan.thisConversationCantBeResumedOrNoLonger',
          'This conversation can’t be resumed or no longer exists. History may still be visible. Draft saved.'
        )
      }
    }
    if (status === 404) {
      return failure(
        translate(
          'roan.resourceNotFound404CheckTheTaskOr',
          'Resource not found (404). Check the task or server URL.'
        )
      )
    }
    if (status === 403) {
      return failure(
        translate(
          'roan.roanOSDeniedTheRequest403CheckYour',
          'ROAN OS denied the request (403). Check your permissions.'
        )
      )
    }
  }
  if (result.errorMsg) {
    return failure(result.errorMsg)
  }
  return failure(
    translate(
      'roan.deliveryNotConfirmedCheckTheTaskListBefore',
      'Delivery not confirmed. Check the task list before retrying.'
    )
  )
}

export function poolHistoryLabels(t = translate) {
  return {
    user: t('roan.poolHistoryMe', 'Me: '),
    assistant: t('roan.poolHistoryAI', 'AI: ')
  }
}

export async function send(
  session: DraftSession,
  api: ChatApi,
  newKey: () => string,
  options?: Pick<
    RoanSubmitInput,
    'repo' | 'baseRef' | 'allowDispatchTools' | 'adapter' | 'workspace'
  >,
  current?: () => boolean
): Promise<SentMessage | undefined> {
  const { text, history, items, busy, recovery } = session.state
  const { project, expectedOwner } = session.scope
  if (
    !project ||
    !expectedOwner ||
    busy ||
    (!text.trim() && !history) ||
    (recovery && (session.parent || history || !current?.() || !checkoutReady(recovery))) ||
    items.some((item) => !item.id || item.issue || recovery?.sourceIds.includes(item.id))
  ) {
    return
  }
  session.update({
    busy: translate('roan.sending548', 'Sending…'),
    error: '',
    blockedTurn: false,
    quotaRefusal: undefined,
    copied: undefined
  })
  try {
    if (recovery) {
      if (
        !current ||
        !(await session.checkRecovery(api, recovery, current, 'send')) ||
        !current()
      ) {
        return
      }
      const { repo, baseRef } = recovery.checkout
      options = {
        ...(repo ? { repo, ...(baseRef ? { baseRef } : {}) } : {}),
        ...(options?.allowDispatchTools !== undefined
          ? { allowDispatchTools: options.allowDispatchTools }
          : {})
      }
    }
    // Keep editable text separate until submission so retrying cannot duplicate the transcript.
    const labels = history && poolHistoryLabels()
    const prompt =
      history && labels
        ? [...history.map((line) => labels[line.role] + line.text), text]
            .filter(Boolean)
            .join('\n\n')
        : text
    const workspace = options?.workspace
    const key = session.parent && !workspace ? undefined : JSON.stringify([options, labels])
    if (key !== session.optionsKey) {
      session.requestKey = undefined
    }
    session.optionsKey = key
    session.requestKey ??= newKey()
    const result = await api.submitTask({
      project,
      expectedOwner,
      prompt,
      idempotencyKey: session.requestKey,
      // A message that carries code starts its own turn, so it can't join a running one.
      ...(session.parent
        ? {
            continueFrom: session.parent,
            ...(workspace ? { workspace } : { appendIfActive: true })
          }
        : options),
      ...(items.length ? { attachments: items.flatMap((item) => (item.id ? [item.id] : [])) } : {})
    })
    const { task, appended, addition } = result
    if (
      !result.ok ||
      !task?.id ||
      (recovery && task.id === recovery.taskId) ||
      task.project !== project ||
      task.kind !== 'run' ||
      (appended === true
        ? task.id !== session.parent || !addition || !validAddition(addition)
        : task.id === session.parent || (task.continued_from ?? null) !== session.parent)
    ) {
      if (
        recovery &&
        items.length &&
        !result.ok &&
        [
          'BAD_DRAFT',
          'ALREADY_SUBMITTED',
          'ATTACHMENT_EXPIRED',
          'UNKNOWN_ATTACHMENT',
          'ATTACHMENT_NOT_READY',
          'PRIVATE_ATTACHMENT',
          'BAD_ATTACHMENTS',
          'DRAFT_SCOPE_MISMATCH'
        ].includes(result.errorCode ?? '')
      ) {
        session.draftId = undefined
        session.requestKey = undefined
        session.update({ items: items.map(({ name }) => ({ name, issue: 'missing' })) })
      }
      if (quotaRejection(result)) {
        session.requestKey = undefined
      }
      session.update(submissionFailure(session.parent, result))
      return
    }
    session.requestKey = undefined
    session.draftId = undefined
    if (session.drafts && session.parent && !appended) {
      const files = new Map<string, File>()
      let remaining = 32 * 1024 * 1024
      for (const { file, id } of items) {
        if (id && file && file.size <= remaining) {
          files.set(id, file)
          remaining -= file.size
        }
      }
      recent.set(session.drafts, { ...session.scope, taskId: task.id, files })
    }
    session.update({
      text: '',
      history: undefined,
      recovery: undefined,
      items: [],
      transferred: false
    })
    return appended === true ? { ...task, addition } : { ...task, prompt: task.prompt ?? prompt }
  } catch {
    session.update({
      error: translate(
        'roan.connectionLostDraftSavedRetryingWillReuseThis',
        'Connection lost. Draft saved. Retrying will reuse this request ID.'
      )
    })
    return undefined
  } finally {
    session.update({ busy: '' })
  }
}
