import React, { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { NativeComposer } from './NativeComposer'
import { initialMode, rememberMode, poolInfo, type Mode } from './execution-target'
import { ArrowUp, Download } from 'lucide-react'
import { NativeChatUserBubble } from '../native-chat/messages/rows/NativeChatUserBubble'
import { NativeChatAttachButton } from '../native-chat/composer/controls/NativeChatAttachButton'
import { NativeChatComposerPrimaryButton } from '../native-chat/composer/controls/NativeChatComposerPrimaryButton'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import type { RoanTaskDetail, RoanTaskEvent } from '../../../../shared/roan/types'
import { getRoanAuthState } from './roan-auth-state'
import { getRoanProjectState, projectOptionValue } from './roan-project-state'
import { getRoanUiState } from './roan-ui-state'
import { ChatDraft, loadParents, matchesScope, sendOnEnter, type ChatApi, type Scope } from './project-chat'
import { roanStatusLabel, roanStatusTone } from './RoanTaskList'

function authorized(scope: Scope): boolean {
  const auth = getRoanAuthState().status
  const projects = getRoanProjectState()
  return Boolean(auth?.configured && auth.me && auth.reviewOwner === scope.expectedOwner &&
    scope.project && projects.current === scope.project && projects.loaded && !projects.error &&
    projects.projects.some(p => projectOptionValue(p) === scope.project))
}

function field(value: unknown, key: string): string {
  if (!value || typeof value !== 'object') return ''
  const item = (value as Record<string, unknown>)[key]
  return typeof item === 'string' ? item : ''
}

function Output({ scope, taskId, file }: { scope: Scope; taskId: string; file: unknown }): React.JSX.Element {
  const [message, setMessage] = useState('')
  const api: ChatApi = window.api.roan
  const id = field(file, 'id')
  const ready = field(file, 'status') === 'ready' && !field(file, 'storage_error')
  async function save(): Promise<void> {
    if (!authorized(scope) || !api.saveChatOutput || !ready) return
    setMessage('正在保存…')
    try {
      const res = await api.saveChatOutput({ ...scope, taskId, id })
      setMessage(res.ok ? '已保存' : '未保存，请重试')
    } catch {
      setMessage('保存失败，请重试')
    }
  }
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2 rounded-md border p-2 text-xs">
      <span className="min-w-0 flex-1">{field(file, 'name') || '产物'}</span>
      <Button size="xs" variant="outline" onClick={() => void save()}
        disabled={!ready || !api.saveChatOutput || message === '正在保存…'}>
        <Download className="size-3" />
        {!ready ? '暂不可用' : !api.saveChatOutput ? '当前版本不支持下载' : '下载'}
      </Button>
      <span role="status">{message}</span>
    </div>
  )
}

function Turn({ task, scope, events }: {
  task: RoanTaskDetail
  scope: Scope
  events?: RoanTaskEvent[]
}): React.JSX.Element {
  const result = task.result
  const answer = typeof result === 'string' ? result : field(result, 'final_text')
  const notes = Array.isArray(task.progress_notes) ? task.progress_notes : []
  const error = [task.error_code || field(result, 'error_code'), task.error_msg || field(result, 'error_msg')]
    .filter(Boolean).join(' · ')
  const files = Array.isArray(task.attachments) ? task.attachments : []
  const latest = events?.at(-1)
  return (
    <article className="space-y-3 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <NativeChatUserBubble className="ml-auto whitespace-pre-wrap">
        {task.prompt || task.title || task.id}
        {files.filter(f => field(f, 'role') === 'input').map(f => (
          <div key={field(f, 'id')} className="text-xs text-muted-foreground">{field(f, 'name')}</div>
        ))}
      </NativeChatUserBubble>
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <strong className="text-foreground">ROAN</strong>
        <span className={`rounded-full px-2 py-0.5 ${roanStatusTone(task.status)}`}>
          {roanStatusLabel(task.status)}
        </span>
        {task.worker_label || task.worker_id}
        {field(task, 'stage') || latest?.kind}
      </div>
      {task.status === 'queued' && (
        <div className="text-xs text-muted-foreground">
          {typeof task.queue_position === 'number' && `队列位置 ${task.queue_position} · `}
          {field(task, 'queue_reason_text') || field(task, 'queue_reason') || field(task, 'wait_reason')}
          {' '}{field(task, 'queue_note')}
        </div>
      )}
      {notes.map((note, index) => (
        <div key={index} className="whitespace-pre-wrap border-l-2 pl-3 text-xs text-muted-foreground">
          {field(note, 'text')}
        </div>
      ))}
      {answer && <div className="whitespace-pre-wrap">{answer}</div>}
      {error && <div className="whitespace-pre-wrap text-destructive">{error}</div>}
      {files.filter(f => field(f, 'role') === 'output' && field(f, 'id') &&
        field(f, 'task_id') === task.id).map(f => (
          <Output key={field(f, 'id')} file={f} taskId={task.id} scope={scope} />
        ))}
    </article>
  )
}

export function Transcript({ task, scope, events, details }: {
  task: RoanTaskDetail
  scope: Scope
  events: RoanTaskEvent[]
  details: React.ReactNode
}): React.JSX.Element {
  const [parents, setParents] = useState<RoanTaskDetail[]>([])
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const view = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const { id, continued_from, project, kind } = task
  useEffect(() => {
    let live = true
    setFailed(false)
    setParents([])
    void loadParents({ id, project, continued_from, kind, status: '' }, async parent => {
      const res = await window.api.roan.getTask(parent)
      return res.ok ? res.task : undefined
    }, () => live && authorized(scope)).then(rows => {
      if (live) setParents(rows)
    }).catch(() => {
      if (live) setFailed(true)
    })
    return () => { live = false }
  }, [id, continued_from, project, kind, retry, scope])
  useLayoutEffect(() => {
    const el = view.current
    if (el && follow.current) el.scrollTop = el.scrollHeight
  }, [task, parents, events])
  return (
    <div ref={view} className="scrollbar-sleek min-h-0 flex-1 space-y-6 overflow-auto px-4 py-4 select-text"
      onScroll={e => {
        const el = e.currentTarget
        follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 48
      }}>
      {continued_from && !parents.length && (
        <div className="text-xs text-muted-foreground">
          {failed ? <Button size="xs" variant="outline" onClick={() => setRetry(n => n + 1)}>
            早期消息读取失败，重试
          </Button> : '正在读取早期消息…'}
        </div>
      )}
      {parents.map(parent => <Turn key={parent.id} task={parent} scope={scope} />)}
      <Turn key={id} task={task} scope={scope} events={events} />
      <details onToggle={event => { follow.current = !event.currentTarget.open }}>
        <summary className="cursor-pointer text-xs text-muted-foreground">查看原任务详情与回执</summary>
        <div className="mt-3 space-y-4">{details}</div>
      </details>
    </div>
  )
}

export function ChatComposer({ drafts, task, enabled, accepted }: {
  drafts: Record<Mode, ChatDraft>
  task: RoanTaskDetail | null
  enabled: boolean
  accepted: (task: RoanTaskDetail) => void
}): React.JSX.Element {
  const [choice, choose] = useState(() => ({
    context: drafts.pool, mode: initialMode(drafts.pool.scope, drafts.pool.parent)
  }))
  if (choice.context !== drafts.pool) {
    choose({ context: drafts.pool, mode: initialMode(drafts.pool.scope, drafts.pool.parent) })
  }
  const mode = choice.mode
  const draft = drafts[mode]
  const { busy, text, items, error } = useSyncExternalStore(draft.subscribe, draft.snapshot)
  const input = useRef<HTMLInputElement>(null)
  const active = useRef<ChatDraft | null>(null)
  useLayoutEffect(() => {
    active.current = draft
    return () => { active.current = null }
  }, [draft])
  const api: ChatApi = window.api.roan
  const pending = items.some(item => !item.id)
  const canSend = enabled && !busy && !pending && Boolean(text.trim())
  const current = (): boolean => active.current === draft && authorized(draft.scope) &&
    matchesScope(draft.scope, getRoanAuthState().status?.reviewOwner, getRoanProjectState().current,
      getRoanUiState().selectedTaskId, draft.parent)
  async function send(): Promise<void> {
    if (mode !== 'pool' || !canSend || !current()) return
    const task = await draft.send(api, createNonSecureContextUuid)
    if (task && current()) accepted(task)
  }
  return (
    <div className="mx-3 mb-3 max-h-[55%] shrink-0 overflow-auto rounded-xl border border-border bg-background p-2 shadow-sm focus-within:border-ring">
      <div className="flex flex-wrap gap-1" role="group" aria-label="执行位置">
        {(['local', 'ssh', 'pool'] as const).map(value => (
          <Button key={value} type="button" size="xs" disabled={Boolean(busy)}
            aria-pressed={mode === value} variant={mode === value ? 'default' : 'outline'}
            onClick={() => {
              if (!current() || draft.snapshot().busy) return
              choose({ context: drafts.pool, mode: value })
              rememberMode(draft.scope, value)
            }}>
            {{ local: '本地电脑', ssh: 'SSH 远程主机', pool: 'ROAN 算力池' }[value]}
          </Button>
        ))}
      </div>
      {mode !== 'pool' ? (
        <NativeComposer key={JSON.stringify([mode, draft.scope.expectedOwner, draft.scope.project, draft.parent])}
          mode={mode} draft={draft} current={current} enabled={enabled} />
      ) : <>
      <div className="px-1 pt-1 text-xs text-muted-foreground [overflow-wrap:anywhere]">
        {task ? "本轮记录 · " : ""}{poolInfo(task, getRoanAuthState().status?.source)}
      </div>
      {items.map((item, index) => (
        <div key={index} className="flex items-center gap-2 text-xs">
          <span className="min-w-0 flex-1 truncate">{item.name}</span>
          {!item.id && '未上传'}
          <Button variant="ghost" size="xs" disabled={Boolean(busy)}
            onClick={() => { if (current()) void draft.remove(api, item) }}>移除</Button>
        </div>
      ))}
      {error && <div role="alert" className="p-1 text-xs text-destructive">{error}</div>}
      {pending && !busy && <Button size="xs" variant="outline"
        onClick={() => void draft.upload(api, [], current)}>重试上传</Button>}
      <Textarea rows={3} aria-label="项目消息" value={text} readOnly={Boolean(busy)}
        placeholder={draft.parent ? '继续这段对话…' : '向 ROAN 发送项目消息…'}
        className="max-h-48 resize-none border-0 px-2 shadow-none focus-visible:ring-0 dark:bg-transparent"
        onChange={event => draft.edit(event.target.value)}
        onKeyDown={event => {
          if (event.key === 'Enter' && event.repeat && !event.shiftKey) event.preventDefault()
          if (sendOnEnter(event.nativeEvent)) {
            event.preventDefault()
            event.stopPropagation()
            void send()
          }
        }} />
      <div className="flex items-center gap-2">
        <input key={draft.parent ?? "new"} hidden multiple type="file" ref={input} onChange={event => {
          const files = Array.from(event.target.files ?? [])
          event.target.value = ''
          if (files.length) void draft.upload(api, files, current)
        }} />
        <NativeChatAttachButton disabled={!enabled || Boolean(busy) || !api.uploadChatAttachment}
          onAttach={() => input.current?.click()} />
        <span role="status" className="min-w-0 flex-1 text-xs text-muted-foreground">
          {busy || (!api.uploadChatAttachment ? '当前版本暂不支持附件' : 'Enter 发送 · Shift+Enter 换行')}
        </span>
        <NativeChatComposerPrimaryButton aria-label="发送" title="发送" disabled={!canSend}
          onClick={() => void send()}><ArrowUp className="size-4" /></NativeChatComposerPrimaryButton>
      </div>
      </>}
    </div>
  )
}
