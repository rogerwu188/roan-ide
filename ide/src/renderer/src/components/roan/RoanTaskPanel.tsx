import { RoanController } from './RoanController'
import { useTranslate } from '@/i18n/use-translate'
import React, { useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { useRoanTaskFeed } from './use-roan-task-feed'
import { type ChatDraft, chatHeads, draftFor, hasDraft, stagePoolEntry } from './project-chat'
import { PoolHistoryAttachment } from './PoolHistoryAttachment'
import { RoanSelectedTask } from './RoanSelectedTask'
import { PoolWorkspaceNotice } from './PoolWorkspaceNotice'
import { ChatComposer } from './RoanProjectChat'
import { getRoanAuthState, useRoanAuth } from './roan-auth-state'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { RoanDictationButton } from './RoanDictationButton'
import { taskResultBranch } from '../../../../shared/roan/task-repository'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { RoanRecentReceipts } from './RoanRecentReceipts'
import { RoanProjectPicker, RoanProjectSelect } from './RoanProjectSelect'
import {
  getRoanProjectState,
  projectOptionLabel,
  projectOptionValue,
  refreshRoanProjects,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'
import { getRoanUiState, roanUi, useRoanUi } from './roan-ui-state'
import { RoanTaskList, roanStatusLabel, roanStatusTone } from './RoanTaskList'

export { roanStatusLabel, roanStatusTone }

export function findTaskBranch(detail: RoanTaskDetail | null | undefined): string | null {
  return taskResultBranch(detail)?.name ?? null
}

export function RoanTaskPanel({
  drafts,
  onNewConversation = roanUi.newConversation
}: {
  drafts: Map<string, ChatDraft>
  onNewConversation?: () => void
}): React.JSX.Element {
  const { current: project } = useRoanProjects()
  const { status } = useRoanAuth()
  const { conversation } = useRoanUi()
  return (
    <ProjectPanel
      key={JSON.stringify([status?.reviewOwner, project, conversation])}
      project={project}
      onNewConversation={onNewConversation}
      drafts={drafts}
    />
  )
}

function PendingMessage({
  draft,
  ready,
  input
}: {
  draft: ChatDraft
  ready: boolean
  input: React.RefObject<HTMLTextAreaElement | null>
}): React.JSX.Element {
  const t = useTranslate()

  const { text, items, history } = useSyncExternalStore(draft.subscribe, draft.snapshot)
  return (
    <>
      {history && <PoolHistoryAttachment messages={history} draft={draft} disabled={!ready} />}
      {items.map((item, i) => (
        <div key={i} className="truncate px-2">
          {item.name}
        </div>
      ))}
      <Textarea
        ref={input}
        data-dictation-input=""
        rows={3}
        aria-label={t('roan.messageAwaitingProjectSelection', 'Message awaiting project selection')}
        value={text}
        readOnly={!ready}
        placeholder={
          ready
            ? t(
                'roan.writeAMessageSelectAProjectToSend',
                'Write a message. Select a project to send or attach files…'
              )
            : t('roan.checkingAccountAndProject', 'Checking account and project…')
        }
        className="max-h-48 resize-none border-0 px-2 shadow-none focus-visible:ring-0 dark:bg-transparent"
        onChange={(event) => draft.edit(event.target.value)}
      />
    </>
  )
}

function ProjectPanel({
  project,
  onNewConversation,
  drafts
}: {
  onNewConversation: () => void
  project: string
  drafts: Map<string, ChatDraft>
}): React.JSX.Element {
  const t = useTranslate()

  const { workspace, switchedProject } = useRoanUi()
  const [allTasks, setAllTasks] = useState(false)
  const pendingMessage = useRef<HTMLTextAreaElement>(null)
  const history = Boolean(project) && !allTasks
  const { status } = useRoanAuth()
  const projectState = useRoanProjects()
  const { projects, loaded, error } = projectState
  const expectedOwner = status?.reviewOwner ?? ''
  const myName = status?.me?.name?.trim() ?? ''
  const scope = useMemo(() => ({ project, expectedOwner }), [project, expectedOwner])
  const ready = Boolean(expectedOwner && status?.configured && status.me && loaded)
  const activeProject = projects.find((p) => projectOptionValue(p) === project)
  const allowed = ready && !error && !!project && !!activeProject
  const canChoose = ready && !error && !project && !projectState.loading
  const selection = useRoanTaskFeed(project, myName)
  const {
    selectedId,
    mineOnly,
    events,
    loading,
    detail,
    feed,
    taskEvents,
    detailError,
    currentList,
    refreshList,
    accepted
  } = selection
  const composerDrafts = useMemo(() => {
    const forMode = (mode: 'pool' | 'local' | 'ssh', parent = scope.project ? selectedId : null) =>
      draftFor(drafts, scope, parent, mode)
    return {
      pool: forMode('pool'),
      local: forMode('local'),
      ssh: forMode('ssh'),
      newPool: forMode('pool', null)
    }
  }, [drafts, scope, selectedId])

  const recovery = useSyncExternalStore(composerDrafts.newPool.subscribe, () =>
    Boolean(composerDrafts.newPool.snapshot().recovery)
  )
  const chat = allowed && (!selectedId || detail?.kind === 'run')
  const taskProject =
    canChoose && detail?.kind === 'run' && detail.project
      ? projects.find((option) => projectOptionValue(option) === detail.project)
      : undefined

  function enterProject(value: string, parent: string | null = null): void {
    if (
      !canChoose ||
      !value.trim() ||
      projectState !== getRoanProjectState() ||
      status !== getRoanAuthState().status ||
      selectedId !== getRoanUiState().selectedTaskId ||
      !projects.some((option) => projectOptionValue(option) === value) ||
      (parent &&
        (detailError || parent !== selectedId || !taskProject || detail?.project !== value))
    ) {
      return
    }

    const pending = composerDrafts.newPool
    const { text, items, transferred, history } = pending.snapshot()
    if (transferred && !parent) {
      stagePoolEntry(
        drafts,
        { expectedOwner, project: value },
        { prompt: text, history, files: items.flatMap((item) => (item.file ? [item.file] : [])) }
      )
      pending.stage({})
    } else if (text && !items.length && !history) {
      const target = { expectedOwner, project: value }
      const draft = draftFor(drafts, target, parent, 'pool')
      if (hasDraft(draft)) {
        toast.info(
          t(
            'roan.thisProjectAlreadyHasADraftYourText',
            'This project already has a draft. Your text is saved under All projects.'
          )
        )
      } else {
        draft.edit(text)
        pending.edit('')
      }
    }
    // 切项目默认清空选中项。只有明确点击续聊时才恢复原任务。
    selectRoanProject(value)
    if (parent) {
      roanUi.selectTask(parent)
    }
  }

  const tasks = currentList?.tasks
  const heads = history && tasks ? chatHeads(tasks, project) : tasks
  // Without the sidebar, leave the parked terminal launcher clear of both the chat scrollbar and composer.
  return (
    <div className="grid min-h-0 flex-1 grid-cols-[min(35%,320px)_minmax(0,1fr)] gap-2 overflow-hidden [[data-shell-card]:has([data-floating-terminal-toggle]):not(:has([data-right-sidebar-open]))_&]:pr-12">
      <div className="flex min-h-0 min-w-0 flex-col overflow-auto rounded-lg border border-border">
        <div
          className="flex items-center gap-2 border-b border-border px-3 py-2"
          data-testid="roan-task-project-bar"
        >
          {!project && projects.length > 0 ? (
            <RoanProjectSelect
              id="roan-task-project"
              testId="roan-task-project-select"
              projects={projects}
              value=""
              emptyOptionLabel={t('roan.allProjects', 'All projects')}
              ariaLabel={t('roan.project', 'Project')}
              disabled={!canChoose}
              onChange={(value) => enterProject(value)}
            />
          ) : (
            <RoanProjectPicker
              className="min-w-0 flex-1"
              id="roan-task-project"
              allowAll
              showLabel={false}
              testId="roan-task-project-select"
            />
          )}
          {allowed && <RoanController scope={scope} label={projectOptionLabel(activeProject)} />}
        </div>
        <div className="flex flex-wrap items-center gap-1 border-b px-3 py-2">
          {/* Long labels can use 0.5rem of each gutter without moving short labels. */}
          <div className="flex min-w-0 justify-center">
            <Button
              size="xs"
              className="h-auto min-h-6 max-w-[calc(100%+1rem)] whitespace-normal wrap-anywhere"
              disabled={project ? !allowed : !expectedOwner}
              onClick={onNewConversation}
            >
              {t('roan.newConversation', '＋ New conversation')}
            </Button>
          </div>
          {project && (
            <Button size="xs" variant="outline" onClick={() => setAllTasks((value) => !value)}>
              {history ? t('roan.allTasks', 'All tasks') : t('roan.history', 'History')}
            </Button>
          )}
          <div
            role="group"
            aria-label={t('roan.taskSubmitter', 'Submitted by')}
            className="ml-auto flex rounded-lg bg-muted p-0.5"
          >
            {[true, false].map((mine) => (
              <Button
                key={String(mine)}
                type="button"
                size="xs"
                variant="ghost"
                aria-pressed={mineOnly === mine}
                className="h-5 px-1.5 text-muted-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-sm"
                onClick={() => roanUi.setMineOnly(mine)}
              >
                {mine ? t('roan.taskMine', 'Mine') : t('roan.taskAll', 'All')}
              </Button>
            ))}
          </div>
        </div>
        <RoanTaskList
          orderKey={
            expectedOwner
              ? JSON.stringify(['roan.taskOrder', expectedOwner, project, mineOnly, history])
              : undefined
          }
          myName={myName}
          history={history}
          tasks={heads}
          detail={detail}
          taskEvents={taskEvents}
          forbidden={feed.forbidden}
          error={currentList?.error ?? null}
          loading={loading || !currentList}
          selectedId={selectedId}
          onRefresh={() => void refreshList()}
        />
        <RoanRecentReceipts events={events} project={project} />
      </div>

      <div className="flex min-h-0 flex-col overflow-hidden rounded-lg border border-border">
        {!selectedId && recovery && allowed ? (
          <div className="flex-1" />
        ) : !selectedId ? (
          <div className="flex flex-1 items-center justify-center text-xs text-muted-foreground">
            {allowed
              ? t(
                  'roan.startAConversationWithAProjectMessage',
                  'Start a conversation with a project message'
                )
              : t(
                  'roan.selectAnAccessibleProjectOrViewTasksOn',
                  'Select an accessible project or view tasks on the left'
                )}
          </div>
        ) : (
          <RoanSelectedTask
            key={selectedId}
            selection={selection}
            drafts={drafts}
            scope={
              taskProject ? { project: projectOptionValue(taskProject), expectedOwner } : scope
            }
            myName={myName}
            mode={chat ? 'thread' : taskProject ? 'single' : 'details'}
          />
        )}
        {!expectedOwner && (
          <div className="p-2 text-xs text-destructive">
            {t(
              'roan.cantVerifyYourAccountCheckYourSignIn',
              'Can’t verify your account. Check your sign-in status.'
            )}
          </div>
        )}
        {error && (
          <Button size="xs" variant="outline" onClick={() => void refreshRoanProjects()}>
            {t(
              'roan.couldntLoadProjectPermissionsRetry',
              'Couldn’t load project permissions. Retry'
            )}
          </Button>
        )}
        {!project && (
          <div className="mx-3 mb-3 max-h-[55%] shrink-0 space-y-2 overflow-auto rounded-xl border bg-background p-2 text-xs shadow-sm focus-within:border-ring">
            {taskProject ? (
              <div className="flex flex-wrap items-center gap-2">
                <span className="min-w-0 break-all">
                  {t('roan.owningProject', 'Project “{{project}}”', {
                    project: projectOptionLabel(taskProject)
                  })}
                </span>
                <Button
                  type="button"
                  size="xs"
                  disabled={!!detailError}
                  onClick={() => enterProject(projectOptionValue(taskProject), selectedId)}
                >
                  {t('roan.continueInThisProject', 'Continue in this project')}
                </Button>
              </div>
            ) : (
              canChoose &&
              detail?.kind === 'run' &&
              !detailError && (
                <p className="text-muted-foreground">
                  {t(
                    'roan.cantContinueWithoutVerifyingProjectAccess',
                    'Can’t continue without verifying project access.'
                  )}
                </p>
              )
            )}
            {workspace && <PoolWorkspaceNotice workspace={workspace} />}
            <PendingMessage draft={composerDrafts.newPool} ready={ready} input={pendingMessage} />
            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label={t('roan.projectForNewConversation', 'Project for new conversation')}
                className="min-w-0 flex-1 rounded-md border bg-background p-1"
                value=""
                disabled={!canChoose || !projects.length}
                onChange={(event) => enterProject(event.target.value)}
              >
                <option value="" disabled>
                  {t(
                    'roan.chooseAProjectToStartAConversation',
                    'Choose a project to start a conversation'
                  )}
                </option>
                {canChoose &&
                  projects.map((option) => (
                    <option key={projectOptionValue(option)} value={projectOptionValue(option)}>
                      {projectOptionLabel(option)}
                    </option>
                  ))}
              </select>
              <RoanDictationButton input={pendingMessage} disabled={!ready} compact />
              <Button type="button" size="xs" disabled>
                {t('roan.send', 'Send')}
              </Button>
            </div>
          </div>
        )}
        {allowed && activeProject && switchedProject === project && (
          <p role="status" className="mx-3 mb-2 text-xs text-muted-foreground wrap-anywhere">
            {t('roan.switchedToProject', 'Switched to {{project}}', {
              project: projectOptionLabel(activeProject)
            })}
          </p>
        )}
        {allowed && (!detail || chat) && (
          <ChatComposer
            project={activeProject}
            workspace={workspace}
            drafts={composerDrafts}
            task={detail}
            enabled={chat && !detailError}
            accepted={accepted}
          />
        )}
      </div>
    </div>
  )
}
