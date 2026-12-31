import { useEffect, useMemo } from 'react'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { readWorkspaceResult } from '../../../../shared/roan/workspace-result'
import { NativeChatEmptyState } from '../native-chat/host-access/NativeChatEmptyState'
import { Transcript } from './RoanTranscript'
import {
  applyPoolResult,
  poolResultPending,
  poolTaskActive,
  refreshPoolTask,
  usePoolResult,
  type PoolTab,
  type PoolChat,
  type PoolChatState
} from './pool-chat'
import type { Scope } from './project-chat'
import { pollRoan } from './roan-poll'
import { refreshRoanProjects, useRoanProjects } from './roan-project-state'
import { useTaskEvents } from './use-task-events'

/** What the reply changed in the local folder. The latest reply is written there on arrival. */
function PoolResult({
  task,
  scope,
  latest,
  waiting,
  worktreePath
}: {
  task: RoanTaskDetail
  scope: Scope
  latest: boolean
  waiting: boolean
  worktreePath?: string
}): React.JSX.Element | null {
  const t = useTranslate()
  const result = readWorkspaceResult(task)
  const { applied, busy, error } = usePoolResult(scope.expectedOwner, task.id)
  const delivered = result?.state === 'delivered'
  useEffect(() => {
    if (delivered && worktreePath) {
      // An earlier reply may be older than the folder, so only its past outcome is read.
      void applyPoolResult(scope, task.id, worktreePath, !latest)
    }
  }, [delivered, latest, scope, task.id, worktreePath])
  if (!result) {
    return null
  }
  let content: React.ReactNode = null
  if (result.state === 'unchanged') {
    content = t('roan.workspaceUnchanged', 'No files were changed.')
  } else if (waiting) {
    content = t('roan.workspaceWaiting', 'Waiting for the code changes from the last reply…')
  } else if (result.state === 'failed' || result.state === 'pending') {
    content = (
      <span className="text-destructive">
        {t('roan.workspaceResultFailed', 'The code changes couldn’t be brought back.')}
        {result.state === 'failed' && result.error && ` ${result.error}`}
      </span>
    )
  } else if (busy) {
    content = t('roan.workspaceApplying', 'Writing the changes to your local folder…')
  } else if (error) {
    content = (
      <span className="flex flex-wrap items-center gap-2">
        <span className="text-destructive">{error}</span>
        {worktreePath && (
          <Button
            type="button"
            size="xs"
            variant="outline"
            onClick={() => void applyPoolResult(scope, task.id, worktreePath, false)}
          >
            {t('roan.retry', 'Retry')}
          </Button>
        )}
      </span>
    )
  } else if (applied) {
    content = (
      <>
        <p>
          {t(
            'roan.workspaceApplied',
            'Files updated in your local folder: {{files}}. They are uncommitted changes.',
            { files: applied.files }
          )}
        </p>
        {applied.conflicts.map(({ path, copy }) => (
          <p key={path}>
            {copy
              ? t(
                  'roan.workspaceConflict',
                  'You also changed {{path}}. Your file was kept, and the version from this reply was saved as {{copy}}.',
                  { path, copy }
                )
              : t(
                  'roan.workspaceConflictDeleted',
                  'You also changed {{path}}. This reply deleted it, but your file was kept.',
                  { path }
                )}
          </p>
        ))}
      </>
    )
  }
  return content ? (
    <div role="status" className="space-y-1 border-l-2 pl-3 text-xs text-muted-foreground">
      {content}
    </div>
  ) : null
}

/** A compute pool conversation in a native chat tab. */
export function PoolChatView({
  chat,
  state,
  draftScope,
  worktreePath
}: {
  chat: PoolChat
  state: PoolChatState
  draftScope: PoolTab
  worktreePath?: string
}): React.JSX.Element {
  const t = useTranslate()
  const { owner, project, taskId } = chat
  const { task } = state
  const projects = useRoanProjects()
  const scope = useMemo<Scope>(
    () => ({ expectedOwner: owner, project, inTab: true }),
    [owner, project]
  )
  const refresh = useMemo(() => () => refreshPoolTask(draftScope, taskId), [draftScope, taskId])
  const feed = useTaskEvents(taskId, refresh)
  const waiting = poolResultPending(state)
  const live = !task || waiting || poolTaskActive(state)
  useEffect(() => (live ? pollRoan(refresh, 3000) : undefined), [live, refresh])
  const unlisted = !projects.loaded && !projects.loading
  useEffect(() => {
    if (unlisted) {
      void refreshRoanProjects()
    }
  }, [unlisted])
  if (!task || !projects.loaded) {
    return state.loadFailed ? (
      <NativeChatEmptyState
        kind="error"
        message={t('roan.poolChatLoadFailed', 'Couldn’t load this conversation. Trying again…')}
      />
    ) : (
      <NativeChatEmptyState kind="loading" />
    )
  }
  return (
    <Transcript
      task={task}
      scope={scope}
      events={feed.events}
      feed={feed}
      note={(row, latest) => (
        <PoolResult
          task={row}
          scope={scope}
          latest={latest}
          waiting={latest && waiting}
          worktreePath={worktreePath}
        />
      )}
    />
  )
}
