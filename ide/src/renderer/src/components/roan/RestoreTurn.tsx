import { useLayoutEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import type { restoreFailure } from '../../../../shared/roan/restore-turn'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { draftFor, poolHistoryLabels, type ChatDraft, type Scope } from './project-chat'
import { checkoutReady, type DraftItem, type Recovery } from './project-chat-recovery'
import { authorized } from './roan-chat-scope'
import { getRoanAuthState } from './roan-auth-state'
import { getRoanProjectState, selectRoanProject } from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

// A draft can contain several same-named files without server IDs.
const fileKeys = new WeakMap<{ name: string }, number>()
let nextFileKey = 0
export function fileRowKey(file: { name: string }): number {
  let key = fileKeys.get(file)
  if (key === undefined) {
    key = nextFileKey++
    fileKeys.set(file, key)
  }
  return key
}

export function RestoreTurn({
  reason,
  task,
  scope,
  drafts,
  name
}: {
  reason: NonNullable<ReturnType<typeof restoreFailure>>
  task: RoanTaskDetail
  scope: Scope
  drafts: Map<string, ChatDraft>
  name: string
}) {
  const t = useTranslate()
  const [state, setState] = useState<'busy' | 'occupied' | 'unverified'>()
  const lock = useRef(false)
  const mounted = useRef(false)
  useLayoutEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  async function start() {
    const auth = getRoanAuthState()
    const projects = getRoanProjectState()
    const ui = getRoanUiState()
    const target = draftFor(drafts, scope, null, 'pool')
    const current = () =>
      mounted.current &&
      !auth.loading &&
      !projects.loading &&
      authorized(scope, true) &&
      auth === getRoanAuthState() &&
      projects === getRoanProjectState() &&
      ui === getRoanUiState() &&
      ui.selectedTaskId === task.id &&
      target === draftFor(drafts, scope, null, 'pool')
    if (lock.current) {
      return
    }
    lock.current = true
    setState('busy')
    const result = await target.recover(
      window.api.roan,
      task,
      auth.status?.baseUrl ?? '',
      name,
      current
    )
    lock.current = false
    if (result !== 'ready' || !current()) {
      setState(result === 'occupied' ? 'occupied' : 'unverified')
      return
    }
    if (!projects.current) {
      selectRoanProject(scope.project)
    }
    roanUi.newConversation()
  }
  return (
    <div className="space-y-2 leading-relaxed">
      <p>
        {reason === 'missing'
          ? t(
              'roan.restoreMissing',
              'The previous workspace archive is missing. Continuing here may fail again. Start a new conversation.'
            )
          : reason === 'pending'
            ? t(
                'roan.restorePending',
                'The previous workspace archive isn’t ready. Try again later or start a new conversation.'
              )
            : t(
                'roan.restoreUnavailable',
                'The previous workspace couldn’t be loaded. Try again later or start a new conversation.'
              )}
      </p>
      <p className="text-muted-foreground">
        {t(
          'roan.restoreFiles',
          'This error doesn’t mean your files were deleted. You can review the draft before sending.'
        )}
      </p>
      {typeof task.prompt === 'string' && task.prompt.trim() && (
        <Button
          type="button"
          size="sm"
          className="h-auto min-h-8 max-w-full whitespace-normal"
          disabled={state === 'busy'}
          onClick={() => void start()}
        >
          {state === 'busy'
            ? t('roan.checkingAccountAndProjectAccess', 'Checking account and project access…')
            : t('roan.restoreNew', 'Resend in a new conversation')}
        </Button>
      )}
      {state === 'occupied' && (
        <p role="alert" className="text-status-warning-text">
          {t(
            'roan.restoreOccupied',
            'New conversation already has a draft. Review it there first. Nothing was overwritten.'
          )}
        </p>
      )}
      {state === 'unverified' && (
        <p role="alert" className="text-destructive">
          {t(
            'roan.restoreVerifyFailed',
            'Couldn’t verify the account, project or original task. Refresh and try again.'
          )}
        </p>
      )}
    </div>
  )
}

function UnattachedOutputs({
  outputs,
  outputsPartial
}: Pick<Recovery, 'outputs' | 'outputsPartial'>) {
  const t = useTranslate()
  if (!outputs) {
    return (
      <p className="text-status-warning-text">
        {t(
          'roan.restoreOutputsUnknown',
          'We couldn’t verify past outputs. They aren’t attached to this draft.'
        )}
      </p>
    )
  }
  if (!outputs.length) {
    return null
  }
  return (
    <div className="space-y-1 border-t pt-2">
      <p className="font-medium text-status-warning-text">
        {outputsPartial
          ? t(
              'roan.restoreOutputsPartial',
              'Files from the last successful turn aren’t attached. This list may be incomplete.'
            )
          : t('roan.restoreOutputs', 'Unattached files from the last successful turn ({{total}})', {
              total: outputs.length
            })}
      </p>
      <ul className="max-h-28 list-disc space-y-1 scrollbar-sleek overflow-y-auto pl-4 select-text">
        {outputs.map((output) => (
          <li key={fileRowKey(output)}>
            <bdi>{output.name}</bdi>
            {output.issue && (
              <span className="text-muted-foreground">
                {' · '}
                {output.issue === 'unknown'
                  ? t('roan.restoreOutputStatusUnknown', 'Status unknown')
                  : output.issue === 'expired'
                    ? t('roan.runExpired', 'Expired')
                    : t('roan.restoreMissingFile', 'Unavailable')}
              </span>
            )}
          </li>
        ))}
      </ul>
      <p className="text-muted-foreground">
        {t('roan.restoreAddOutputs', 'Attach any files you need manually.')}
      </p>
    </div>
  )
}

export function RecoveryReview({
  recovery,
  draft,
  items,
  disabled
}: {
  recovery: Recovery
  draft: ChatDraft
  items: DraftItem[]
  disabled: boolean
}) {
  const t = useTranslate()
  const { checkout, original, repos, context } = recovery
  const labels = poolHistoryLabels(t)
  const field = 'min-w-0 w-full rounded-md border bg-background px-2 py-1.5 text-foreground'
  return (
    <div className="mx-1 my-2 space-y-2 rounded-lg border bg-muted/30 p-3 text-xs [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <p className="font-medium">
          {t(
            'roan.restoreDraft',
            'New conversation draft · The previous workspace was not restored.'
          )}
        </p>
        <Button
          size="xs"
          variant="ghost"
          disabled={disabled}
          onClick={() => draft.discardRecovery()}
        >
          {t('roan.restoreCancel', 'Discard resend')}
        </Button>
      </div>
      {original.repo && original.baseRef && (
        <p className="text-muted-foreground select-text">
          {t('roan.restoreOriginal', 'Original task used {{repo}} · {{base}}', {
            repo: original.repo,
            base: original.baseRef
          })}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <label className="min-w-0 flex-[1_1_10rem] space-y-1">
          <span>{t('roan.repository', 'Repository')}</span>
          <select
            className={field}
            disabled={disabled}
            value={checkout.repo ?? '?'}
            onChange={(event) => {
              const repo = event.target.value
              draft.chooseCheckout(repo === original.repo ? original : { repo })
            }}
          >
            <option value="?" disabled>
              {t('roan.selectRepository', 'Select a repository')}
            </option>
            {repos.map((repo) => (
              <option key={repo} value={repo}>
                {repo}
              </option>
            ))}
            {!repos.length && (
              <option value="">{t('roan.restoreNoRepo', 'Continue without a repository')}</option>
            )}
          </select>
        </label>
        {checkout.repo && (
          <label className="min-w-0 flex-[1_1_10rem] space-y-1">
            <span>{t('roan.baseBranchBaseRef', 'Base branch (base_ref)')}</span>
            <input
              className={field}
              disabled={disabled}
              value={checkout.baseRef ?? ''}
              placeholder={checkout.baseRef === '' ? t('roan.defaultBranch', 'Default branch') : ''}
              onChange={(event) =>
                draft.chooseCheckout({ ...checkout, baseRef: event.target.value || undefined })
              }
            />
          </label>
        )}
      </div>
      {!checkoutReady(recovery) && (
        <div className="flex flex-wrap items-center gap-2 text-status-warning-text">
          <span>
            {repos.length
              ? t(
                  'roan.restoreChoose',
                  'Check the repository and choose a base branch before sending.'
                )
              : t(
                  'roan.restoreNoLinked',
                  'No verified repository. Confirm whether to continue without one.'
                )}
          </span>
          {checkout.repo && (
            <Button
              size="xs"
              variant="outline"
              disabled={disabled}
              onClick={() => draft.chooseCheckout({ ...checkout, baseRef: '' })}
            >
              {t('roan.restoreDefault', 'Use default branch')}
            </Button>
          )}
        </div>
      )}
      <UnattachedOutputs outputs={recovery.outputs} outputsPartial={recovery.outputsPartial} />
      {context.length > 0 && (
        <details>
          <summary className="cursor-pointer font-medium">
            {t('roan.restoreContext', 'Review excerpts from the last successful turn (optional)')}
          </summary>
          <div className="mt-2 max-h-36 space-y-1 scrollbar-sleek overflow-auto border-t pt-2">
            {context.map(({ role, text }) => (
              <p key={role} className="whitespace-pre-wrap">
                <strong>{labels[role]}</strong>
                {text}
              </p>
            ))}
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span className="text-muted-foreground">
              {t('roan.restoreReference', 'Reference file only. Your message stays separate.')}
            </span>
            {!items.some((item) => item.context) && (
              <Button
                size="xs"
                variant="outline"
                disabled={disabled || !window.api.roan.uploadChatAttachment}
                onClick={() => draft.attachContext()}
              >
                {t('roan.restoreAttach', 'Attach excerpts')}
              </Button>
            )}
          </div>
        </details>
      )}
    </div>
  )
}

export function InputIssue({ issue }: { issue: NonNullable<DraftItem['issue']> }) {
  const t = useTranslate()
  const labels = {
    unknown: t('roan.restoreCountUnknown', 'Count unknown'),
    bound: t('roan.restoreBound', 'Bound to original task'),
    expired: t('roan.runExpired', 'Expired'),
    missing: t('roan.restoreMissingFile', 'Unavailable')
  }
  return <span className="text-status-warning-text">{labels[issue]}</span>
}

export function ReplaceInput({
  item,
  draft,
  current,
  disabled
}: {
  item: DraftItem
  draft: ChatDraft
  current: () => boolean
  disabled: boolean
}) {
  const t = useTranslate()
  const picker = useRef<HTMLInputElement>(null)
  return (
    <>
      <input
        ref={picker}
        type="file"
        multiple={item.issue === 'unknown'}
        hidden
        onChange={(event) => {
          const files = Array.from(event.target.files ?? [])
          event.target.value = ''
          if (files.length && !disabled && current()) {
            void draft.upload(window.api.roan, files, current, item)
          }
        }}
      />
      <Button
        size="xs"
        variant="outline"
        disabled={disabled || !window.api.roan.uploadChatAttachment}
        onClick={() => picker.current?.click()}
      >
        {t('roan.restoreReplace', 'Reupload')}
      </Button>
    </>
  )
}
