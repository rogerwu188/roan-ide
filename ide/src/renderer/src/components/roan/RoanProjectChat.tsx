import { PoolQuota, QuotaNotice } from './PoolQuota'
import { markQuotaExhausted } from './member-quota'
import { taskEnded } from '../../../../shared/roan/workspace-result'
import { useTranslate } from '@/i18n/use-translate'
import React, { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { fileRowKey, InputIssue, RecoveryReview, ReplaceInput } from './RestoreTurn'
import { checkoutReady } from './project-chat-recovery'
import { NativeComposer } from './NativeComposer'
import { DispatchToolsOption, useDispatchTools } from './RoanDispatchTools'
import { ExecutionSummary } from './ExecutionSummary'
import { RoanComposerTools } from './RoanComposerTools'
import { machineLabel } from './task-progress'
import { poolInfo, type Mode } from './execution-target'
import { ArrowUp } from 'lucide-react'
import { useKeepFloatingTerminalTriggerClear } from '../floating-terminal/trigger/floating-terminal-trigger-keep-clear'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import {
  currentRepository,
  poolRepository,
  projectBaseRef,
  repositoryBaseRef,
  type PickedRepository,
  type PoolWorkspace
} from './pool-workspace'
import { LinkedRepositorySelect, ProjectRepositorySetup } from './ProjectRepository'
import { PoolWorkspaceNotice } from './PoolWorkspaceNotice'
import { PoolHistoryAttachment } from './PoolHistoryAttachment'
import type { RoanProjectOption, RoanTaskDetail } from '../../../../shared/roan/types'
import { canRunRoanNative } from '../../../../shared/roan/execution-policy'
import { getRoanAuthState, useRoanAuth } from './roan-auth-state'
import { getRoanProjectState, projectOptionValue } from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'
import {
  type ChatDraft,
  hasDraft,
  matchesScope,
  sendOnEnter,
  type ChatApi,
  type SentMessage
} from './project-chat'
import { pastedChatFiles, pastedChatText } from './project-chat-paste'

import { authorized } from './roan-chat-scope'
export { Transcript } from './RoanTranscript'

export function ChatComposer({
  drafts,
  project,
  workspace,
  task,
  enabled,
  accepted
}: {
  project?: RoanProjectOption
  workspace?: PoolWorkspace | null
  drafts: Record<Mode, ChatDraft> & { newPool: ChatDraft }
  task: RoanTaskDetail | null
  enabled: boolean
  accepted: (task: SentMessage) => void
}): React.JSX.Element | null {
  const t = useTranslate()

  const { status } = useRoanAuth()
  const nativeAllowed = canRunRoanNative(status)
  const [choice, choose] = useState<{ context: ChatDraft; mode: Mode }>(() => ({
    context: drafts.pool,
    mode: 'pool'
  }))
  // Revoking access must unmount the native composer without moving its text to the pool.
  if (choice.context !== drafts.pool || (!nativeAllowed && choice.mode !== 'pool')) {
    choose({ context: drafts.pool, mode: 'pool' })
  }
  const mode = nativeAllowed ? choice.mode : 'pool'
  const draft = drafts[mode]
  const dispatch = useDispatchTools(mode === 'pool' && !draft.parent)
  const { busy, text, history, items, error, quotaRefusal, blockedTurn, copied, recovery } =
    useSyncExternalStore(draft.subscribe, draft.snapshot)
  const message = useRef<HTMLTextAreaElement>(null)
  const active = useRef<ChatDraft | null>(null)
  const composing = useRef(false)
  const handledPastes = useRef(new WeakSet<Event>())
  useLayoutEffect(() => {
    active.current = draft
    return () => {
      active.current = null
    }
  }, [draft])
  const api: ChatApi = window.api.roan
  const pending = items.some((item) => !item.id)
  const defaults = poolRepository(project, workspace)
  const projectValue = project ? projectOptionValue(project) : ''
  const [picked, setPicked] = useState<PickedRepository | null>(null)
  const { repo, baseRef } = currentRepository(defaults, projectValue, picked)
  const pick = (repo: string, baseRef: string): void =>
    setPicked({ project: projectValue, repo, baseRef })
  const needsRepo = recovery
    ? !checkoutReady(recovery)
    : !draft.parent && defaults.repos.length > 0 && !repo
  const unresolved = items.some((item) => item.issue)
  const canSend = enabled && !busy && !needsRepo && !unresolved && Boolean(text.trim() || history)
  const current = (): boolean =>
    active.current === draft &&
    authorized(draft.scope) &&
    (!recovery ||
      (recovery.site === getRoanAuthState().status?.baseUrl &&
        recovery.name === (getRoanAuthState().status?.me?.name?.trim() ?? ''))) &&
    (mode === 'pool' || canRunRoanNative(getRoanAuthState().status)) &&
    matchesScope(
      draft.scope,
      getRoanAuthState().status?.reviewOwner,
      getRoanProjectState().current,
      getRoanUiState().selectedTaskId,
      draft.parent
    )
  // Only a user's own ⌘V/Ctrl+V event supplies files here: the same draft.upload,
  // limits, retry, removal and scope checks as the + picker. Text alone stays default paste.
  function paste(event: React.ClipboardEvent<HTMLTextAreaElement>): void {
    if (!enabled || !api.uploadChatAttachment || composing.current || draft.snapshot().busy) {
      return
    }
    const native = event.nativeEvent
    if (handledPastes.current.has(native)) {
      return
    }
    const files = pastedChatFiles(event.clipboardData)
    if (!files.length) {
      return
    }
    handledPastes.current.add(native)
    if (!current()) {
      return
    }
    // Labels or local paths of the copied files are not prompt text; real mixed text keeps the default paste.
    if (!pastedChatText(event.clipboardData, files)) {
      event.preventDefault()
    }
    void draft.upload(api, files, current)
  }
  async function send(): Promise<void> {
    if (mode !== 'pool' || !canSend || !current()) {
      return
    }
    if (pending) {
      await draft.upload(api, [], current)
      if (!current() || draft.snapshot().items.some((item) => !item.id)) {
        return
      }
    }
    if (!draft.parent && !dispatch.current()) {
      return
    }
    const task = await draft.send(
      api,
      createNonSecureContextUuid,
      {
        ...(!recovery && repo
          ? { repo, ...(baseRef.trim() ? { baseRef: baseRef.trim() } : {}) }
          : {}),
        ...(dispatch.enabled !== undefined ? { allowDispatchTools: dispatch.enabled } : {})
      },
      () => current() && dispatch.current()
    )
    if (draft.snapshot().quotaRefusal && current()) {
      markQuotaExhausted(draft.scope.expectedOwner)
    }
    if (task && current()) {
      accepted(task)
    }
  }
  async function copyToNew(): Promise<void> {
    const auth = getRoanAuthState()
    const projects = getRoanProjectState()
    const ui = getRoanUiState()
    const live = (): boolean =>
      current() &&
      !auth.loading &&
      !projects.loading &&
      auth === getRoanAuthState() &&
      projects === getRoanProjectState() &&
      ui === getRoanUiState()
    if (mode !== 'pool' || !live()) {
      return
    }
    const ready = await draft.copyInputTo(drafts.newPool, window.api.roan, projectOptionValue, live)
    if (ready && live()) {
      roanUi.selectTask(null)
    }
  }
  // A detail poll may lose the parent while the continuation is in flight.
  const missingParent = Boolean(draft.parent && !task)
  const hidden = missingParent && (mode !== 'pool' || (!text && !items.length && !busy))
  const composer = useRef<HTMLDivElement>(null)
  useKeepFloatingTerminalTriggerClear(composer, !hidden)
  if (hidden) {
    return null
  }
  return (
    <div
      ref={composer}
      className={`mx-3 mb-3 shrink-0 scrollbar-sleek overflow-auto rounded-xl border border-border bg-background p-2 shadow-sm focus-within:border-ring ${recovery ? 'max-h-[95%]' : 'max-h-[55%]'}`}
    >
      <div className="flex flex-wrap gap-1" role="group" aria-label={t('roan.runOn', 'Run on')}>
        {nativeAllowed ? (
          (['pool', 'local', 'ssh'] as const).map((value) => (
            <Button
              key={value}
              type="button"
              size="xs"
              disabled={Boolean(busy) || missingParent}
              aria-pressed={mode === value}
              variant={mode === value ? 'default' : 'outline'}
              onClick={() => {
                if (
                  !current() ||
                  draft.snapshot().busy ||
                  !canRunRoanNative(getRoanAuthState().status)
                ) {
                  return
                }
                if (value === 'pool' && mode !== 'pool' && text && !hasDraft(drafts.pool)) {
                  drafts.pool.edit(text)
                }
                choose({ context: drafts.pool, mode: value })
              }}
            >
              {
                {
                  local: t('roan.thisComputer', 'This computer'),
                  ssh: t('roan.sshHost', 'SSH host'),
                  pool: t('roan.roanComputePool', 'ROAN compute pool')
                }[value]
              }
            </Button>
          ))
        ) : (
          <span className="px-1 text-xs font-medium">
            {t('roan.roanComputePool', 'ROAN compute pool')}
          </span>
        )}
        {mode === 'pool' && status?.reviewOwner && (
          <PoolQuota owner={status.reviewOwner} working={!!task && !taskEnded(task)} />
        )}
      </div>
      {mode !== 'pool' ? (
        <NativeComposer
          key={JSON.stringify([mode, draft.scope.expectedOwner, draft.scope.project, draft.parent])}
          mode={mode}
          draft={draft}
          current={current}
          enabled={enabled}
        />
      ) : (
        <>
          <div className="px-1 pt-2 text-xs text-muted-foreground [overflow-wrap:anywhere]">
            {nativeAllowed && (
              <ExecutionSummary
                mode="pool"
                host={t('roan.assignedByROANComputePool', 'Assigned by ROAN compute pool')}
                status={status}
              />
            )}
            {poolInfo(
              task && { ...task, worker_label: machineLabel(task.worker_label), worker_id: null }
            )}
          </div>
          {recovery && (
            <RecoveryReview recovery={recovery} draft={draft} items={items} disabled={!!busy} />
          )}
          {!recovery && !draft.parent && project && !defaults.repos.length && (
            <ProjectRepositorySetup
              key={projectValue}
              project={projectValue}
              workspace={workspace}
              disabled={!!busy}
              canSend={canSend}
              onSend={() => void send()}
            />
          )}
          {!recovery && !draft.parent && defaults.repos.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 px-1 pt-2 text-xs">
              <LinkedRepositorySelect
                repos={defaults.repos}
                repo={repo}
                disabled={!!busy}
                onChange={(repo) => pick(repo, repositoryBaseRef(project, workspace, repo))}
              />
              <input
                className="min-w-0 flex-1 rounded-md border bg-background px-2 py-1"
                aria-label={t('roan.baseBranchBaseRef', 'Base branch (base_ref)')}
                disabled={!!busy || !repo}
                value={baseRef}
                placeholder={t('roan.defaultBranch', 'Default branch')}
                onChange={(event) => pick(repo, event.target.value)}
              />
            </div>
          )}
          {!recovery &&
            !draft.parent &&
            workspace &&
            repo &&
            repo === defaults.local &&
            !projectBaseRef(project, repo) && (
              <PoolWorkspaceNotice workspace={workspace} disabled={!!busy} />
            )}
          {dispatch.enabled !== undefined && (
            <div className="px-1 pt-2">
              <DispatchToolsOption choice={dispatch} disabled={!!busy} />
            </div>
          )}
          {draft.previous && (
            <p className="p-1 text-xs text-muted-foreground">
              {t(
                'roan.poolPriorDraft',
                'Your previous draft will be available under New conversation after you send this one.'
              )}
            </p>
          )}
          {history && <PoolHistoryAttachment messages={history} draft={draft} disabled={!!busy} />}
          {unresolved && (
            <p role="alert" className="px-1 py-2 text-xs text-status-warning-text">
              {items.some((item) => item.issue === 'unknown')
                ? t(
                    'roan.restoreCheckFiles',
                    'We couldn’t verify how many files were attached. Reupload any missing files or select Remove to continue without them.'
                  )
                : t(
                    'roan.restoreResolve',
                    'Reupload or remove each unavailable attachment before sending.'
                  )}
            </p>
          )}
          {items.map((item) => (
            <div
              key={fileRowKey(item)}
              className="flex flex-wrap items-center gap-2 px-1 py-0.5 text-xs"
            >
              <span className="min-w-0 flex-[1_1_8rem] [overflow-wrap:anywhere]">{item.name}</span>
              {item.issue ? (
                <InputIssue issue={item.issue} />
              ) : (
                !item.id &&
                (recovery
                  ? t('roan.restoreWillUpload', 'Will upload a new copy')
                  : t('roan.notUploaded', 'Not uploaded'))
              )}
              <div className="ml-auto flex items-center gap-2">
                {item.issue && (
                  <ReplaceInput
                    item={item}
                    draft={draft}
                    current={current}
                    disabled={!!busy || !enabled}
                  />
                )}
                <Button
                  variant="ghost"
                  size="xs"
                  disabled={Boolean(busy) || missingParent}
                  onClick={() => {
                    if (current()) {
                      void draft.remove(api, item)
                    }
                  }}
                >
                  {t('roan.remove', 'Remove')}
                </Button>
              </div>
            </div>
          ))}
          {quotaRefusal ? (
            <QuotaNotice message={quotaRefusal} />
          ) : (
            error && (
              <div
                role="alert"
                className="whitespace-pre-wrap break-words p-1 text-xs text-destructive"
              >
                {error}
              </div>
            )
          )}
          {blockedTurn && (
            <div className="space-y-1 p-1 text-xs text-muted-foreground">
              <p>
                {t(
                  'roan.selectNewConversationOnTheLeftYouCan',
                  'Select + New conversation on the left. You can also copy only this draft. It won’t include history or be sent automatically.'
                )}
              </p>
              {items.length > 0 && (
                <p>
                  {t(
                    'roan.attachmentsStayInTheOriginalDraftAddThem',
                    'Attachments stay in the original draft. Add them again in the new conversation if needed.'
                  )}
                </p>
              )}
              <Button
                type="button"
                size="xs"
                variant="outline"
                disabled={Boolean(busy) || !text.trim()}
                onClick={() => void copyToNew()}
              >
                {t('roan.copyDraftToNewConversation', 'Copy draft to new conversation')}
              </Button>
            </div>
          )}
          {copied && (
            <div role="status" className="p-1 text-xs text-muted-foreground">
              {t(
                'roan.draftCopiedReviewAndSendItManually',
                'Draft copied. Review and send it manually.'
              )}
              {copied === 'withoutFiles' &&
                t(
                  'roan.attachmentsStayedInTheOriginalDraftAddThem',
                  'Attachments stayed in the original draft. Add them again if needed.'
                )}
            </div>
          )}
          {pending && error && enabled && !busy && (
            <Button size="xs" variant="outline" onClick={() => void draft.upload(api, [], current)}>
              {t('roan.retryUpload', 'Retry upload')}
            </Button>
          )}
          <Textarea
            key={draft.parent ?? 'new'}
            ref={message}
            data-dictation-input=""
            rows={3}
            aria-label={t('roan.projectMessage', 'Project message')}
            value={text}
            readOnly={Boolean(busy)}
            placeholder={
              draft.parent
                ? t('roan.continueThisConversation', 'Continue this conversation…')
                : t('roan.sendAProjectMessageToROAN', 'Send a project message to ROAN…')
            }
            className="max-h-48 resize-none border-0 px-2 shadow-none focus-visible:ring-0 dark:bg-transparent"
            onChange={(event) => draft.edit(event.target.value)}
            onPaste={paste}
            onCompositionStart={() => {
              composing.current = true
            }}
            onCompositionEnd={() => {
              composing.current = false
            }}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && event.repeat && !event.shiftKey) {
                event.preventDefault()
              }
              if (!recovery && sendOnEnter(event.nativeEvent)) {
                event.preventDefault()
                event.stopPropagation()
                void send()
              }
            }}
          />
          <div className="flex items-center gap-2">
            <RoanComposerTools
              key={draft.parent ?? 'new'}
              input={message}
              draft={draft}
              current={current}
              canAttach={enabled}
              disabled={Boolean(busy)}
            />
            <span role="status" className="min-w-0 flex-1 text-xs text-muted-foreground">
              {busy ||
                (!enabled
                  ? t(
                      'roan.sendingPausedUntilTaskDetailsAreAvailable',
                      'Sending paused until task details are available.'
                    )
                  : !api.uploadChatAttachment
                    ? t(
                        'roan.attachmentsArentSupportedInThisVersion',
                        'Attachments aren’t supported in this version'
                      )
                    : recovery
                      ? t('roan.restoreManual', 'Review, then click Send. Enter adds a new line.')
                      : t(
                          'roan.enterToSendShiftEnterForANew',
                          'Enter to send · Shift+Enter for a new line'
                        ))}
            </span>
            <Button
              type="button"
              variant="composer-primary"
              size={quotaRefusal ? 'sm' : 'icon-sm'}
              className={quotaRefusal ? undefined : 'pointer-coarse:size-11'}
              aria-label={
                quotaRefusal ? t('roan.memberQuotaResend', 'Resend') : t('roan.send', 'Send')
              }
              title={quotaRefusal ? t('roan.memberQuotaResend', 'Resend') : t('roan.send', 'Send')}
              disabled={!canSend}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => void send()}
            >
              {quotaRefusal ? (
                t('roan.memberQuotaResend', 'Resend')
              ) : (
                <ArrowUp className="size-4" />
              )}
            </Button>
          </div>
        </>
      )}
    </div>
  )
}
