import { memo, useMemo, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  BookOpen,
  Check,
  ChevronRight,
  CircleX,
  FileMinus,
  FilePen,
  FilePlus,
  ListChecks,
  LoaderCircle,
  LockKeyhole,
  Plug,
  Search,
  Terminal,
  Timer
} from 'lucide-react'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { useNativeChatPacedText } from '../native-chat/markdown/use-native-chat-paced-text'
import { Button } from '@/components/ui/button'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { useRunClock } from './run-clock'
import { duration, startTime, time } from './task-progress'
import { taskTimeline, type Action, type Phase, type Step, type Todo } from './task-timeline'
import type { TaskFeed } from './use-task-events'

export const MessageMarkdown = memo(function MessageMarkdown({ text }: { text: string }) {
  return (
    <div className="min-w-0 space-y-2 overflow-x-auto [&_a]:underline [&_blockquote]:border-l-2 [&_blockquote]:pl-3 [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_code]:text-[0.9em] [&_h1]:font-semibold [&_h2]:font-semibold [&_h3]:font-semibold [&_ol]:list-decimal [&_ol]:pl-5 [&_pre]:overflow-auto [&_pre]:rounded-md [&_pre]:bg-muted [&_pre]:p-3 [&_td]:border [&_td]:px-2 [&_th]:border [&_th]:px-2 [&_ul]:list-disc [&_ul]:pl-5">
      <Markdown
        skipHtml
        remarkPlugins={[remarkGfm]}
        components={{
          img: ({ alt }) => <span>{alt}</span>,
          a: ({ href, children }) =>
            href && /^https?:\/\//i.test(href) ? (
              <a
                href={href}
                onClick={(e) => {
                  e.preventDefault()
                  void window.api.roan.openExternal(href)
                }}
              >
                {children}
              </a>
            ) : (
              <span>{children}</span>
            )
        }}
      >
        {text}
      </Markdown>
    </div>
  )
})

function LiveMessage({ row }: { row: Extract<Step, { type: 'message' }> }) {
  const root = useRef<HTMLDivElement>(null)
  const { text } = useNativeChatPacedText(row.key, row.text, true, root)
  return (
    <div
      ref={root}
      aria-busy="true"
      className="[&_p:last-child]:after:ml-1 [&_p:last-child]:after:inline-block [&_p:last-child]:after:h-3.5 [&_p:last-child]:after:w-0.5 [&_p:last-child]:after:bg-current [&_p:last-child]:after:align-middle [&_p:last-child]:after:motion-safe:animate-pulse"
    >
      <MessageMarkdown text={text} />
    </div>
  )
}

const icons = {
  command: Terminal,
  read: BookOpen,
  edit: FilePen,
  create: FilePlus,
  delete: FileMinus,
  search: Search,
  tool: Plug
}

function title(row: Action, t: Translate) {
  const value = { name: row.title }
  switch (row.kind) {
    case 'command':
      return (
        row.title ||
        (row.state === 'running'
          ? t('roan.runCommand', 'Running a command')
          : t('roan.stepOneCommand', 'Ran 1 command'))
      )
    case 'read':
      return t('roan.stepRead', 'Read {{name}}', value)
    case 'edit':
      return t('roan.stepEdit', 'Edit {{name}}', value)
    case 'delete':
      return t('roan.stepDelete', 'Delete {{name}}', value)
    case 'create':
      return t('roan.stepCreate', 'Create {{name}}', value)
    case 'search':
      return t('roan.stepSearch', 'Search for {{name}}', value)
    default:
      return row.title || t('roan.runTool', 'Using a tool')
  }
}

function Elapsed({ row, separator = false }: { row: Action | Phase; separator?: boolean }) {
  const t = useTranslate()
  const now = useRunClock(row.end === undefined)
  if (!row.at || (row.end !== undefined && row.end <= row.at)) {
    return null
  }
  return (
    <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
      {separator && ' · '}
      {duration((row.end ?? now) - row.at, t)}
    </span>
  )
}

function Badge({ state }: { state: Action['state'] }) {
  if (state === 'running') {
    return <LoaderCircle className="size-3.5 shrink-0 text-primary motion-safe:animate-spin" />
  }
  if (state === 'failed') {
    return <CircleX className="size-3.5 shrink-0 text-destructive" />
  }
  return <Check className="size-3.5 shrink-0 text-status-success" />
}

function ActionRow({ row }: { row: Action }) {
  const t = useTranslate()
  const Icon = icons[row.kind]
  const [open, setOpen] = useState(false)
  const expandable = !!(row.input || row.output)
  return (
    <div className="min-w-0">
      <button
        type="button"
        aria-expanded={expandable ? open : undefined}
        disabled={!expandable}
        onClick={() => setOpen(!open)}
        className="flex w-full min-w-0 items-center gap-2 rounded-md px-1.5 py-1 text-left text-[13px] text-muted-foreground enabled:hover:bg-muted enabled:hover:text-foreground"
      >
        <Icon className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 truncate">{title(row, t)}</span>
        <Elapsed row={row} />
        <Badge state={row.state} />
        {expandable && (
          <ChevronRight className={open ? 'size-3.5 shrink-0 rotate-90' : 'size-3.5 shrink-0'} />
        )}
      </button>
      {open && expandable && (
        <div className="scrollbar-sleek mx-1 mb-2 max-h-56 overflow-auto rounded-md border bg-muted/40 font-mono text-xs leading-5">
          {row.input && (
            <pre className="px-3 py-2 whitespace-pre-wrap">
              {row.kind === 'command' && '$ '}
              {row.input}
            </pre>
          )}
          {row.output && (
            <pre className="border-t px-3 py-2 whitespace-pre-wrap text-muted-foreground">
              {row.output}
            </pre>
          )}
        </div>
      )}
    </div>
  )
}

function PhaseRow({ row }: { row: Phase }) {
  const t = useTranslate()
  const label =
    row.stage === 'thinking'
      ? t('roan.stepThink', 'Thinking')
      : row.stage === 'start'
        ? t('roan.stepStart', 'Starting the executor')
        : row.stage === 'setup'
          ? t('roan.stepSetup', 'Setting up the environment')
          : t('roan.stepFetch', 'Fetching code')
  return (
    <div className="flex items-center gap-2 px-1.5 text-xs text-muted-foreground">
      <Badge state={row.failed ? 'failed' : row.end === undefined ? 'running' : 'done'} />
      <span>
        {label}
        {row.detail && row.detail !== label ? ` · ${row.detail}` : ''}
      </span>
      <Elapsed row={row} separator />
    </div>
  )
}

function Checklist({ items }: { items: Todo[] }) {
  const t = useTranslate()
  const [checked, setChecked] = useState(() => items.map((item) => item.done))
  return (
    <div className="space-y-1.5 rounded-lg border px-3 py-2.5 text-[13px]">
      <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
        <ListChecks className="size-4" />
        {t('roan.stepPlan', 'Checklist')}
        <span className="ml-auto tabular-nums">
          {checked.filter(Boolean).length}/{items.length}
        </span>
      </div>
      {items.map((item, i) => (
        <label
          className="flex cursor-pointer items-start gap-2"
          key={[i, item.text, item.done, item.current].join('/')}
        >
          <input
            type="checkbox"
            className="peer mt-1 size-3.5 shrink-0 accent-primary"
            checked={checked[i]}
            onChange={() =>
              setChecked((values) => values.map((value, index) => (index === i ? !value : value)))
            }
          />
          <span className="peer-checked:text-muted-foreground peer-checked:line-through">
            {item.text}
          </span>
          {item.current && (
            <LoaderCircle className="mt-1 size-3.5 shrink-0 motion-safe:animate-spin peer-checked:hidden" />
          )}
        </label>
      ))}
    </div>
  )
}

type Commands = {
  type: 'commands'
  key: string
  completed: number
  failed: number
  running?: Action
}

function CommandSummary({ row }: { row: Commands }) {
  const t = useTranslate()
  return (
    <div className="flex flex-wrap items-center gap-2 px-1.5 py-1 text-[13px] text-muted-foreground">
      <Terminal className="size-4 shrink-0" />
      {row.completed > 0 && (
        <span>
          {row.completed === 1
            ? t('roan.stepOneCommand', 'Ran 1 command')
            : t('roan.stepCommands', 'Ran {{n}} commands', { n: row.completed })}
        </span>
      )}
      {row.failed > 0 && (
        <span className="text-destructive">
          {t('roan.stepCommandsFailed', '{{n}} failed', { n: row.failed })}
        </span>
      )}
      {row.running && (
        <span>
          {t('roan.runCommand', 'Running a command')}
          <Elapsed row={row.running} separator />
        </span>
      )}
      <Badge state={row.running ? 'running' : row.failed ? 'failed' : 'done'} />
    </div>
  )
}

function groups(steps: Step[]) {
  const rows: (Step | Commands)[] = []
  for (const step of steps) {
    if (step.type !== 'action' || step.kind !== 'command' || step.title || step.output) {
      rows.push(step)
      continue
    }
    const last = rows.at(-1)
    const batch: Commands =
      last?.type === 'commands'
        ? last
        : { type: 'commands', key: step.key, completed: 0, failed: 0 }
    if (batch !== last) {
      rows.push(batch)
    }
    if (step.state === 'running') {
      batch.running = step
    } else {
      batch.completed++
      if (step.state === 'failed') {
        batch.failed++
      }
    }
  }
  return rows
}

function ProcessDenied() {
  const t = useTranslate()
  return (
    <div className="flex items-center gap-2 py-1 text-xs text-muted-foreground">
      <LockKeyhole className="size-3.5" />
      {t('roan.stepDenied', 'Only the submitter and administrators can see the steps')}
    </div>
  )
}

export function useProcess(task: RoanTaskDetail, feed: TaskFeed | undefined, answer: string) {
  const events = feed?.events
  const closed =
    !!task.finishing || ['succeeded', 'failed', 'cancelled', 'stopped'].includes(task.status)
  const interrupted = closed && task.status !== 'succeeded' && !task.finishing
  const end = time(task.finishing?.since) || time(task.finished_at) || time(events?.at(-1)?.ts)
  const steps = useMemo(
    () => taskTimeline(events ?? [], closed || feed?.latest ? end || 1 : 0, answer, interrupted),
    [events, closed, end, answer, interrupted, feed?.latest]
  )
  const start = startTime(task) || steps[0]?.at
  return { steps, closed, elapsed: start && end ? end - start : 0 }
}

export function RoanTaskProcess({
  process,
  feed,
  onReadEarlier
}: {
  process: ReturnType<typeof useProcess>
  feed: TaskFeed
  onReadEarlier?: () => void
}) {
  const t = useTranslate()
  const { steps, closed, elapsed } = process
  const [open, setOpen] = useState(false)
  const [limit, setLimit] = useState(60)
  const rows = useMemo(() => groups(steps), [steps])
  const hidden = Math.max(0, rows.length - limit)
  if (feed.forbidden) {
    return <ProcessDenied />
  }
  if (!steps.length && !feed.older && !feed.latest) {
    return null
  }
  return (
    <div className="min-w-0 space-y-3">
      {closed && (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className="flex items-center gap-2 rounded-md py-1 text-[13px] text-muted-foreground hover:text-foreground"
        >
          <Timer className="size-4" />
          {t('roan.stepSummary', 'Process · {{n}} steps', {
            n: feed.older || feed.latest ? `${String(steps.length)}+` : steps.length
          })}
          {elapsed > 0 && ` · ${duration(elapsed, t)}`}
          <ChevronRight className={open ? 'size-3.5 rotate-90' : 'size-3.5'} />
        </button>
      )}
      {(!closed || open) && (
        <div className="space-y-2.5">
          {!!(hidden || feed.older) && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={feed.loading}
              onClick={() => {
                onReadEarlier?.()
                setLimit(limit + 60)
                if (!hidden) {
                  feed.older?.()
                }
              }}
            >
              {feed.loading
                ? t('roan.loading', 'Loading…')
                : feed.retry
                  ? t('roan.retry', 'Retry')
                  : t('roan.stepEarlier', 'Load earlier steps')}
            </Button>
          )}
          {rows.map((row, index) => {
            if (
              index < hidden &&
              !(row.type === 'action' && row.state === 'running') &&
              !(row.type === 'commands' && row.running) &&
              !(row.type === 'message' && row.live)
            ) {
              return null
            }
            switch (row.type) {
              case 'commands':
                return <CommandSummary key={row.key} row={row} />
              case 'action':
                return <ActionRow key={row.key} row={row} />
              case 'phase':
                return <PhaseRow key={row.key} row={row} />
              case 'plan':
                return <Checklist key={JSON.stringify(row.items)} items={row.items} />
              case 'message':
                return row.live && index === rows.length - 1 && !closed && !feed.latest ? (
                  <LiveMessage key={row.key} row={row} />
                ) : (
                  <MessageMarkdown key={row.key} text={row.text} />
                )
            }
          })}
          {!onReadEarlier && feed.latest && (
            <Button type="button" variant="ghost" size="xs" onClick={feed.latest}>
              {t('roan.stepLatest', 'Back to latest')}
            </Button>
          )}
        </div>
      )}
    </div>
  )
}
