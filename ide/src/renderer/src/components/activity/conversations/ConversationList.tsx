import React, { useState } from 'react'
import {
  AlarmClock,
  Check,
  CornerUpLeft,
  MessagesSquare,
  RefreshCw,
  Search,
  Trash2
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useTranslate } from '@/i18n/use-translate'
import { groupOf, type Marks } from './dispositions'

export type ChatRow = {
  id: string
  title: string
  project?: string
  updated: number
  status?: string
  live?: boolean
  open: () => void
  remove?: () => void
}
export function ConversationList({
  rows,
  marks,
  change,
  refresh,
  busy,
  failed,
  focus
}: {
  rows: ChatRow[]
  marks: Marks
  change: (row: ChatRow, wake?: number | null) => void
  refresh: () => void
  busy: boolean
  failed: boolean
  focus?: string
}): React.JSX.Element {
  const t = useTranslate()
  const [tab, setTab] = useState<'chats' | 'later' | 'done'>('chats')
  const [query, setQuery] = useState('')
  const [picker, setPicker] = useState('')
  const [date, setDate] = useState('')
  const [now, setNow] = useState(Date.now)
  React.useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 30000)
    return () => window.clearInterval(id)
  }, [])
  const tomorrow = new Date(now)
  tomorrow.setDate(tomorrow.getDate() + 1)
  tomorrow.setHours(9, 0, 0, 0)
  const tabs = {
    chats: t('activityChats.chats', 'Conversations'),
    later: t('activityChats.later', 'Later'),
    done: t('activityChats.done', 'Completed')
  }
  const active = rows.filter(
    (row) =>
      groupOf(marks[row.id], row.updated, now) === tab &&
      [row.title, row.project].some((s) =>
        s?.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())
      )
  )
  active.sort((a, b) =>
    a.id === focus
      ? -1
      : b.id === focus
        ? 1
        : tab === 'later'
          ? (marks[a.id]?.wake ?? 0) - (marks[b.id]?.wake ?? 0)
          : b.updated - a.updated
  )
  const remind = t('activityChats.remind', 'Remind me')
  const schedule = (row: ChatRow, time: number) => {
    change(row, time)
    setPicker('')
    setDate('')
  }
  const back = t('activityChats.back', 'Move back')
  const done = t('activityChats.complete', 'Mark as complete')
  const refreshLabel = t('common.refresh', 'Refresh')
  const remove = t('common.delete', 'Delete')
  return (
    <div className="flex min-h-0 flex-col gap-3">
      <div className="flex items-center gap-1 border-b pb-2">
        {(['chats', 'later', 'done'] as const).map((k) => (
          <Button
            key={k}
            variant={tab === k ? 'secondary' : 'ghost'}
            size="sm"
            aria-pressed={tab === k}
            onClick={() => {
              setTab(k)
              setPicker('')
            }}
          >
            {tabs[k]}
          </Button>
        ))}
        <Button
          className="ml-auto"
          variant="ghost"
          size="icon"
          title={refreshLabel}
          aria-label={refreshLabel}
          disabled={busy}
          onClick={refresh}
        >
          <RefreshCw className={busy ? 'animate-spin' : ''} />
        </Button>
      </div>
      <div className="relative">
        <Search className="absolute left-3 top-2.5 size-4 text-muted-foreground" />
        <Input
          className="pl-9"
          value={query}
          placeholder={t('common.search', 'Search')}
          onChange={(e) => setQuery(e.target.value)}
        />
      </div>
      {failed && (
        <p role="alert" className="text-sm text-destructive">
          {t('activityChats.error', 'Couldn’t load conversation history.')}
        </p>
      )}
      <div className="min-h-0 overflow-auto divide-y">
        {active.map((row) => {
          const wake = marks[row.id]?.wake
          return (
            <div key={row.id} className={row.id === focus ? 'rounded-md bg-accent' : ''}>
              <div className="flex items-center gap-1 px-1 py-2">
                <button
                  className="flex min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-md px-2 py-1 text-left hover:bg-accent"
                  onClick={row.open}
                >
                  <MessagesSquare className="size-4 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">{row.title}</span>
                    <span className="block truncate text-xs text-muted-foreground">
                      {row.project || t('activityChats.none', 'No project')}
                      {row.status && ` · ${row.status}`}
                    </span>
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {new Date(wake ?? row.updated).toLocaleString(undefined, {
                      month: 'short',
                      day: 'numeric',
                      hour: '2-digit',
                      minute: '2-digit'
                    })}
                  </span>
                </button>
                {tab !== 'chats' && (
                  <Button
                    variant="ghost"
                    size="icon"
                    aria-label={back}
                    title={back}
                    onClick={() => change(row)}
                  >
                    <CornerUpLeft />
                  </Button>
                )}
                {tab !== 'done' && (
                  <>
                    <Button
                      variant="ghost"
                      size="icon"
                      title={remind}
                      aria-label={remind}
                      aria-expanded={picker === row.id}
                      onClick={() => {
                        setDate('')
                        setPicker(picker === row.id ? '' : row.id)
                      }}
                    >
                      <AlarmClock />
                    </Button>
                    {!row.live && (
                      <Button
                        variant="ghost"
                        size="icon"
                        title={done}
                        aria-label={done}
                        onClick={() => change(row, null)}
                      >
                        <Check />
                      </Button>
                    )}
                  </>
                )}
                {row.remove && (
                  <Button
                    variant="ghost"
                    size="icon"
                    aria-label={remove}
                    title={remove}
                    onClick={row.remove}
                  >
                    <Trash2 />
                  </Button>
                )}
              </div>
              {picker === row.id && (
                <div className="mb-2 flex flex-wrap items-center gap-2 rounded-md bg-muted p-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => schedule(row, Date.now() + 3600000)}
                  >
                    {t('activityChats.hour', 'In an hour')}
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => schedule(row, tomorrow.getTime())}
                  >
                    {t('activityChats.tomorrow', 'Tomorrow morning')}
                  </Button>
                  <Input
                    aria-label={remind}
                    className="w-auto flex-1"
                    type="datetime-local"
                    value={date}
                    onChange={(e) => setDate(e.target.value)}
                  />
                  <Button
                    size="sm"
                    disabled={!(Date.parse(date) > now)}
                    onClick={() => {
                      if (Date.parse(date) > Date.now()) {
                        schedule(row, Date.parse(date))
                      }
                    }}
                  >
                    {remind}
                  </Button>
                </div>
              )}
            </div>
          )
        })}
        {!active.length && !busy && !failed && (
          <p className="py-8 text-center text-sm text-muted-foreground">
            {t('activityChats.empty', 'No conversations here')}
          </p>
        )}
      </div>
    </div>
  )
}
