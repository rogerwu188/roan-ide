import { taskResultBranch } from '../../../../shared/roan/task-repository'
import { RoanTaskDetails } from './RoanTaskDetails'
import { RoanRunStatus } from './RoanRunStatus'
import { ArrowDown } from 'lucide-react'
import { MessageMarkdown, RoanTaskProcess, useProcess } from './RoanTaskProcess'
import type { TaskFeed } from './use-task-events'
import { serverText } from './server-text'
import { useTranslate } from '@/i18n/use-translate'
import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { isRunning } from './task-progress'
import { RoanTaskOutputs } from './RoanTaskOutputs'
import { authorized } from './roan-chat-scope'
import { NativeChatUserBubble } from '../native-chat/messages/rows/NativeChatUserBubble'
import { Button } from '@/components/ui/button'
import type { RoanTaskAddition, RoanTaskDetail, RoanTaskEvent } from '../../../../shared/roan/types'
import { isTransferUrl } from '../../../../shared/roan/transfer-url'
import { getRoanAuthState } from './roan-auth-state'
import { additionStatus, mergeAdditions } from './project-chat-additions'
import { loadParents, type Scope } from './project-chat'
import { withoutWorkspaceFiles } from '../../../../shared/roan/workspace-result'

function field(value: unknown, key: string): string {
  if (!value || typeof value !== 'object') {
    return ''
  }
  const item = (value as Record<string, unknown>)[key]
  return typeof item === 'string' ? item : ''
}

function InputFile({ file }: { file: unknown }): React.JSX.Element {
  const t = useTranslate()

  const name = field(file, 'name') || t('roan.attachments', 'Attachments')
  const url = field(file, 'url') || field(file, 'download_url')
  // A fresh signature on each poll shouldn't make a loaded image download again.
  const [loaded, setLoaded] = useState('')
  const [failedUrl, setFailedUrl] = useState('')
  const preview =
    field(file, 'mime').startsWith('image/') &&
    (!field(file, 'status') || field(file, 'status') === 'ready') &&
    !field(file, 'storage_error') &&
    isTransferUrl(url, getRoanAuthState().status?.baseUrl ?? '')
  return (
    <div className="mt-1 min-w-0 text-xs text-muted-foreground">
      {preview && url !== failedUrl && (
        <img
          alt={name}
          src={loaded || url}
          referrerPolicy="no-referrer"
          loading="lazy"
          className="mb-1 h-32 w-48 max-w-full rounded-md border bg-background object-contain"
          onLoad={(event) => setLoaded(event.currentTarget.src)}
          onError={() => setFailedUrl(url)}
        />
      )}
      {name}
    </div>
  )
}

function UserMessage({
  prompt,
  files,
  addition
}: {
  prompt: string
  files: unknown[]
  addition?: RoanTaskAddition
}): React.JSX.Element {
  return (
    <div className="space-y-1">
      <NativeChatUserBubble className="ml-auto w-fit whitespace-pre-wrap">
        {prompt}
        {files.map((file, index) => (
          <InputFile key={field(file, 'id') || index} file={file} />
        ))}
      </NativeChatUserBubble>
      {addition && (
        <div
          className={`text-right text-xs ${addition.state === 'failed' ? 'text-destructive' : 'text-muted-foreground'}`}
        >
          {additionStatus(addition)}
        </div>
      )}
    </div>
  )
}

export function TaskId({ id }: { id: string }) {
  const t = useTranslate()
  const [copied, setCopied] = useState<boolean>()
  async function copy() {
    try {
      await window.api.ui.writeClipboardText(id)
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs">
      <code className="break-all select-all">{id}</code>
      <Button type="button" variant="outline" size="xs" onClick={() => void copy()}>
        {copied ? t('roan.runCopied', 'Copied') : t('roan.runCopy', 'Copy task ID')}
      </Button>
      {copied === false && (
        <span role="status">
          {t('roan.runCopyFailed', 'Select the task ID and copy it manually.')}
        </span>
      )}
    </div>
  )
}

function TaskMore({ task }: { task: RoanTaskDetail }) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="w-fit cursor-pointer text-xs text-muted-foreground hover:text-foreground">
        {t('roan.runMore', 'More')}
      </summary>
      <div className="scrollbar-sleek @container mt-2 max-h-[min(30vh,16rem)] space-y-3 overflow-y-auto rounded-lg border p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-xs font-medium">
            {t('roan.viewOriginalTaskAndReceipts', 'View original task and receipts')}
          </h3>
          {open && <TaskId id={task.id} />}
        </div>
        {open && <RoanTaskDetails detail={task} branch={taskResultBranch(task)} />}
      </div>
    </details>
  )
}

export function Turn({
  task: record,
  scope,
  events,
  feed,
  onReadEarlier,
  recovery,
  note
}: {
  recovery?: React.ReactNode
  /** Shown under the reply. */
  note?: React.ReactNode
  task: RoanTaskDetail
  scope: Scope
  events?: RoanTaskEvent[]
  feed?: TaskFeed
  onReadEarlier?: () => void
}): React.JSX.Element {
  const t = useTranslate()

  // A chat tab writes the code to the folder itself, so the bundles aren't files to download.
  const task = useMemo(
    () => (scope.inTab ? withoutWorkspaceFiles(record) : record),
    [record, scope.inTab]
  )
  const outputs = <RoanTaskOutputs task={task} scope={scope} />
  const result = task.result
  const answer =
    (typeof result === 'string' ? result : field(result, 'final_text')) || field(task, 'final_text')
  const process = useProcess(task, feed, answer)
  const adopted =
    Array.isArray(task.recovered_results) &&
    task.recovered_results.some((run) => run?.adopted && run.result?.final_text === answer)
  const notes = Array.isArray(task.progress_notes) ? task.progress_notes : []
  const files = Array.isArray(task.attachments) ? task.attachments : []
  const additions = mergeAdditions(task.additions)
  const byId = new Map(files.map((file) => [field(file, 'id'), file]))
  const attached = new Set<string>()
  const messages = additions.map((addition) => {
    const inputs = Array.isArray(addition.attachments) ? addition.attachments : []
    const attachments = inputs.map((file) => {
      const id = typeof file === 'string' ? file : field(file, 'id')
      if (id) {
        attached.add(id)
      }
      const detail = id && byId.get(id)
      return detail && !field(file, 'url') ? detail : file
    })
    return (
      <React.Fragment key={addition.id}>
        <UserMessage prompt={addition.prompt} files={attachments} addition={addition} />
        {field(addition, 'reply') && <div className="whitespace-pre-wrap">{addition.reply}</div>}
      </React.Fragment>
    )
  })
  return (
    <article className="space-y-3 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <UserMessage
        prompt={task.prompt || task.title || t('roan.runUntitled', 'Untitled task')}
        files={files.filter((f) => field(f, 'role') === 'input' && !attached.has(field(f, 'id')))}
      />
      <RoanRunStatus
        task={task}
        events={events}
        recovery={recovery}
        detailed={!!(!feed || feed.forbidden || process.steps.length || answer)}
      >
        {isRunning(task) && outputs}
      </RoanRunStatus>
      {feed && <RoanTaskProcess process={process} feed={feed} onReadEarlier={onReadEarlier} />}
      {notes.map((note, index) => (
        <div
          key={index}
          className="whitespace-pre-wrap border-l-2 pl-3 text-xs text-muted-foreground"
        >
          {serverText(note, 'text')}
        </div>
      ))}
      {messages}
      {answer && (!adopted || task.finishing) && <MessageMarkdown text={answer} />}
      {!isRunning(task) && outputs}
      {note}
      <TaskMore task={task} />
    </article>
  )
}

export function Transcript({
  task,
  scope,
  events,
  feed,
  single = false,
  recovery,
  note
}: {
  recovery?: React.ReactNode
  note?: (task: RoanTaskDetail, latest: boolean) => React.ReactNode
  task: RoanTaskDetail
  scope: Scope
  events: RoanTaskEvent[]
  feed?: TaskFeed
  single?: boolean
}): React.JSX.Element {
  const t = useTranslate()

  const [parents, setParents] = useState<RoanTaskDetail[]>([])
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const view = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const pinnedTop = useRef(0)
  const [away, setAway] = useState(false)
  const { id, continued_from, project, kind } = task
  useEffect(() => {
    if (single) {
      return
    }
    let live = true
    setFailed(false)
    setParents([])
    void loadParents(
      { id, project, continued_from, kind, status: '' },
      async (parent) => {
        const res = await window.api.roan.getTask(parent)
        return res.ok ? res.task : undefined
      },
      () => live && authorized(scope)
    )
      .then((rows) => {
        if (live) {
          setParents(rows)
        }
      })
      .catch(() => {
        if (live) {
          setFailed(true)
        }
      })
    return () => {
      live = false
    }
  }, [id, continued_from, project, kind, retry, scope, single])
  useLayoutEffect(() => {
    const el = view.current
    if (!el || feed?.latest) {
      return
    }
    const scrollToEnd = () => {
      if (!follow.current) {
        return
      }
      el.scrollTop = el.scrollHeight
      pinnedTop.current = el.scrollTop
    }
    scrollToEnd()
    // Text reveal, details, image loads and composer resizing can all change the bottom.
    const observer = new ResizeObserver(scrollToEnd)
    observer.observe(el)
    for (const child of el.children) {
      observer.observe(child)
    }
    return () => observer.disconnect()
  }, [id, parents, feed?.latest])
  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <div
        ref={view}
        className="scrollbar-sleek min-h-0 flex-1 space-y-6 overflow-auto px-4 py-4 select-text"
        onScroll={(e) => {
          const el = e.currentTarget
          // An animated resize can move the bottom again before our scroll event fires.
          if (follow.current && el.scrollTop === pinnedTop.current) {
            return
          }
          follow.current = el.scrollHeight - el.clientHeight - el.scrollTop <= 2
          if (follow.current) {
            pinnedTop.current = el.scrollTop
          }
          setAway(!follow.current)
        }}
      >
        {!single && continued_from && !parents.length && (
          <div className="text-xs text-muted-foreground">
            {failed ? (
              <Button size="xs" variant="outline" onClick={() => setRetry((n) => n + 1)}>
                {t('roan.couldntLoadEarlierMessagesRetry', 'Couldn’t load earlier messages. Retry')}
              </Button>
            ) : (
              t('roan.loadingEarlierMessages', 'Loading earlier messages…')
            )}
          </div>
        )}
        {parents.map((parent) => (
          <Turn key={parent.id} task={parent} scope={scope} note={note?.(parent, false)} />
        ))}
        <Turn
          key={id}
          task={task}
          scope={scope}
          events={events}
          feed={feed}
          recovery={recovery}
          note={note?.(task, true)}
          onReadEarlier={() => {
            follow.current = false
            setAway(true)
          }}
        />
      </div>
      {(away || feed?.latest) && (
        <Button
          type="button"
          size="xs"
          variant="outline"
          className="absolute bottom-3 left-1/2 -translate-x-1/2 rounded-full bg-background shadow-md"
          onClick={() => {
            follow.current = true
            setAway(false)
            feed?.latest?.()
            if (view.current) {
              view.current.scrollTop = view.current.scrollHeight
              pinnedTop.current = view.current.scrollTop
            }
          }}
        >
          <ArrowDown className="size-3.5" />
          {t('roan.stepLatest', 'Back to latest')}
        </Button>
      )}
    </div>
  )
}
