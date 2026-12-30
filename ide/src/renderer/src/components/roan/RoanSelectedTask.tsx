import { useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { useTranslate } from '@/i18n/use-translate'
import { taskResultBranch } from '../../../../shared/roan/task-repository'
import { restoreFailure } from '../../../../shared/roan/restore-turn'
import { RestoreTurn } from './RestoreTurn'
import { authorized } from './roan-chat-scope'
import type { ChatDraft, Scope } from './project-chat'
import type { useRoanTaskFeed } from './use-roan-task-feed'
import { roanUi } from './roan-ui-state'
import { taskOrigin } from './task-labels'
import { finishingLabel } from './task-progress'
import { roanStatusLabel, roanStatusTone } from './RoanTaskList'
import { RoanTaskDetails } from './RoanTaskDetails'
import { RoanTaskOutputs } from './RoanTaskOutputs'
import { TaskId, Transcript } from './RoanTranscript'

export function RoanSelectedTask({
  selection,
  drafts,
  scope,
  myName,
  mode
}: {
  selection: ReturnType<typeof useRoanTaskFeed>
  drafts: Map<string, ChatDraft>
  scope: Scope
  myName: string
  mode: 'thread' | 'single' | 'details'
}) {
  const t = useTranslate()
  const [cancelBusy, setCancelBusy] = useState(false)
  const { selectedId, detail, feed, taskEvents, detailError, refreshDetail, refreshList } =
    selection
  if (!selectedId) {
    return null
  }
  const failure =
    detail &&
    !detailError &&
    detail.id === selectedId &&
    scope.expectedOwner &&
    authorized(scope, true) &&
    restoreFailure(detail, scope.project)
  const branch = taskResultBranch(detail)
  const active = detail && !['succeeded', 'failed', 'cancelled', 'stopped'].includes(detail.status)

  async function cancelTask() {
    if (!selectedId || cancelBusy) {
      return
    }
    setCancelBusy(true)
    try {
      const res = await window.api.roan.cancelTask(selectedId)
      if (res.ok) {
        toast.success(t('roan.cancellationRequested', 'Cancellation requested'))
        void refreshDetail(selectedId)
        void refreshList()
      } else {
        toast.error(t('roan.couldntCancel', 'Couldn’t cancel'))
      }
    } catch {
      toast.error(t('roan.couldntCancel', 'Couldn’t cancel'))
    }
    setCancelBusy(false)
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5">
        <div className="min-w-0 flex-1">
          <div className="text-sm font-semibold text-foreground [overflow-wrap:anywhere]">
            {detail?.title ||
              (detail ? t('roan.runUntitled', 'Untitled task') : t('roan.loading', 'Loading…'))}
          </div>
        </div>
        {detail?.allow_dispatch_tools === true && (
          <Badge variant="success">
            {t('roan.dispatchToolsEnabled', 'Dispatch tools enabled')}
          </Badge>
        )}
        {detail && mode === 'details' ? (
          <span
            className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${roanStatusTone(detail.status)}`}
          >
            {finishingLabel(detail.finishing, t) || roanStatusLabel(detail.status, t)}
          </span>
        ) : null}
        {branch && !branch.unpublished ? (
          <Button
            type="button"
            size="xs"
            variant="outline"
            onClick={() =>
              roanUi.openDiff({
                taskId: selectedId,
                ref: branch.name,
                label: branch.name,
                repo: detail?.repo ?? undefined,
                project: detail?.project ?? undefined
              })
            }
          >
            {t('roan.viewDiff', 'View diff')}
          </Button>
        ) : null}
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={!!detailError || !detail || mode === 'details'}
          title={
            detail?.project
              ? undefined
              : t(
                  'roan.waitingToVerifyTheOriginalProject',
                  'Waiting to verify the original project'
                )
          }
          onClick={() =>
            roanUi.openNewTask({
              continueFrom: selectedId,
              project: detail?.project ?? undefined,
              prompt: detail?.prompt
                ? t('roan.continue461', 'Continue · {{value0}}', {
                    value0: detail.prompt
                  })
                : ''
            })
          }
        >
          {t('roan.keepEditing', 'Keep editing')}
        </Button>
        {active ? (
          <Button
            type="button"
            size="xs"
            variant="ghost"
            disabled={cancelBusy}
            onClick={() => void cancelTask()}
          >
            {t('roan.cancel', 'Cancel')}
          </Button>
        ) : null}
        {detail && (
          <div className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <span className="[overflow-wrap:anywhere]">{taskOrigin(detail, myName, t)}</span>
            <TaskId key={detail.id} id={detail.id} />
          </div>
        )}
      </div>
      {detailError ? (
        <div className="px-4 py-2 text-xs text-destructive">
          {detailError}
          <Button size="xs" variant="ghost" onClick={() => void refreshDetail(selectedId)}>
            {t('roan.retry', 'Retry')}
          </Button>
        </div>
      ) : null}
      {detail && mode !== 'details' ? (
        <Transcript
          task={detail}
          recovery={
            failure ? (
              <RestoreTurn
                key={detail.id}
                reason={failure}
                task={detail}
                scope={scope}
                drafts={drafts}
                name={myName}
              />
            ) : undefined
          }
          single={mode === 'single'}
          scope={scope}
          events={taskEvents}
          feed={feed}
        />
      ) : (
        <div className="min-h-0 flex-1 space-y-4 overflow-auto px-4 py-3">
          {detail ? (
            <>
              <RoanTaskDetails key={detail.id} detail={detail} branch={branch} feed={feed} />
              {detail.finishing?.stage === 'upload' && (
                <RoanTaskOutputs task={detail} scope={scope} />
              )}
            </>
          ) : (
            !detailError && (
              <div className="text-xs text-muted-foreground">{t('roan.loading', 'Loading…')}</div>
            )
          )}
        </div>
      )}
    </div>
  )
}
