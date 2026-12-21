import React, { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ArrowUp } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { NativeChatComposerPrimaryButton } from '../native-chat/composer/controls/NativeChatComposerPrimaryButton'
import type { TuiAgent } from '../../../../shared/agent-launch/catalog/tui-agent'
import { type ChatDraft, sendOnEnter } from './project-chat'
import { sameDestination, type CheckedTarget, type Destination, type NativeMode } from './execution-target'
import { getRoanAuthState } from './roan-auth-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

type Native = typeof import('./native-execution')
type Row = { target: Destination; agents: TuiAgent[] }

// Rapid location switches can mount a second composer before the first import
// settles. Share only that import, never a host list, account or admission.
let loading: Promise<Native> | undefined
function loadNative(): Promise<Native> {
  loading ??= import('./native-execution').finally(() => { loading = undefined })
  return loading
}

export function NativeComposer({ mode, draft, enabled, current }: {
  mode: NativeMode
  draft: ChatDraft
  enabled: boolean
  current: () => boolean
}): React.JSX.Element {
  const { busy, text, error, uncertain } = useSyncExternalStore(draft.subscribe, draft.snapshot)
  const [rows, setRows] = useState<Row[]>([])
  const [index, setIndex] = useState(-1)
  const [agent, setAgent] = useState<TuiAgent>()
  const [checked, setChecked] = useState<CheckedTarget | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [notice, setNotice] = useState('读取工作区…')
  const [refresh, setRefresh] = useState(0)
  const native = useRef<Native | null>(null)
  const alive = useRef(false)
  const row = rows[index]
  const ready = Boolean(enabled && !busy && !uncertain && row && checked && confirmed &&
    checked.agent === agent && sameDestination(row.target, checked))
  useLayoutEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])

  useEffect(() => {
    let live = true
    setNotice('读取工作区…')
    setRows([])
    setIndex(-1)
    setAgent(undefined)
    setChecked(null)
    setConfirmed(false)
    native.current = null
    void loadNative().then(async bridge => {
      if (!live) return
      const targets = await bridge.list(mode)
      if (!live) return
      const choices = targets.map(target => ({ target, agents: bridge.agents(target) }))
      native.current = bridge
      setRows(choices)
      setNotice(choices.length ? '' : mode === 'ssh'
        ? '请在工作区连接 SSH 配对服务器并打开远端目录。普通 SSH 中继不支持原生聊天。'
        : '请先在工作区打开本地目录。')
    }).catch(() => {
      if (live) setNotice('读取工作区失败，请刷新。')
    })
    return () => { live = false }
  }, [mode, refresh])

  useEffect(() => {
    if (!row || !native.current) return
    let live = true
    if (!agent) {
      setNotice(row.agents.length ? '' : '此目录没有可用的原生聊天执行器。')
      return
    }
    setNotice('正在检查执行位置…')
    void native.current.check(row.target, agent).then(result => {
      if (!live) return
      setChecked(result)
      setNotice(result ? '' : '主机或执行器不可用，请刷新后重新选择。')
    }).catch(() => {
      if (live) setNotice('检查失败，请确认连接和目录。')
    })
    return () => { live = false }
  }, [row, agent])

  async function open(asDraft: boolean): Promise<void> {
    const bridge = native.current
    const valid = (): boolean => alive.current && current() && getRoanUiState().panelOpen &&
      getRoanUiState().tab === 'tasks'
    if (!bridge || !ready || !checked || !valid() || (!asDraft && !text.trim())) return
    const completed = await draft.openNative(async prompt => {
      const auth = await window.api.roan.getAuthStatus()
      if (!valid() || !auth.configured || !auth.me || auth.reviewOwner !== draft.scope.expectedOwner ||
          auth.baseUrl !== getRoanAuthState().status?.baseUrl) return 'failed'
      return bridge.launch(checked, prompt, asDraft, valid)
    })
    if (completed && valid()) roanUi.closePanel()
  }

  const control = 'min-w-0 max-w-full rounded-md border border-input bg-background p-1 text-xs'
  return (
    <div className="space-y-2 p-2 text-xs [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-1">
        <select className={control + ' flex-1'} aria-label="主机与目录" value={index}
          disabled={Boolean(busy)} onChange={event => {
            setIndex(Number(event.target.value))
            setAgent(undefined)
            setChecked(null)
            setConfirmed(false)
          }}>
          <option value={-1} disabled>选择主机与目录</option>
          {rows.map(({ target }, i) => (
            <option key={i} value={i}>{target.host} · {target.path}</option>
          ))}
        </select>
        <Button size="xs" variant="outline" disabled={Boolean(busy)} onClick={() => setRefresh(n => n + 1)}>
          刷新
        </Button>
        <Button size="xs" variant="ghost" disabled={Boolean(busy)} onClick={() => roanUi.closePanel()}>
          去工作区
        </Button>
      </div>
      <div className="text-muted-foreground">
        {mode === 'local'
          ? '本机执行器未显式选池时，使用系统默认或已有账号。'
          : '使用远端执行器账号，不传桌面池凭据。'}
      </div>
      {row && <>
        <div className="select-text">{row.target.host} · {row.target.path}</div>
        <div className="flex flex-wrap items-center gap-2">
          <select className={control} aria-label="原生聊天执行器" value={agent ?? ''}
            disabled={Boolean(busy)} onChange={event => {
              const value = event.target.value
              setAgent(row.agents.find(item => item === value))
              setChecked(null)
              setConfirmed(false)
            }}>
            <option value="" disabled>选择执行器</option>
            {row.agents.map(item => <option key={item} value={item}>{item}</option>)}
          </select>
          <span>{checked?.model ? '预设模型 ' + checked.model : '模型未确认'}</span>
        </div>
      </>}
      {notice && <div role="status" className="text-muted-foreground">{notice}</div>}
      {checked && <label className="flex items-start gap-2">
        <input type="checkbox" checked={confirmed} disabled={Boolean(busy)}
          onChange={e => setConfirmed(e.target.checked)} />
        确认项目「{draft.scope.project}」使用此目录，新建原生对话
      </label>}
      <Textarea rows={3} aria-label="项目消息" value={text} readOnly={Boolean(busy)}
        placeholder="新原生对话，不带入算力池上下文" className="max-h-44 resize-none"
        onChange={event => draft.edit(event.target.value)}
        onKeyDown={event => {
          if (event.key === 'Enter' && !event.shiftKey) {
            event.stopPropagation()
            if (event.repeat) event.preventDefault()
            if (ready && sendOnEnter(event.nativeEvent)) {
              event.preventDefault()
              void open(false)
            }
          }
        }} />
      {error && <div role="alert" className="text-destructive">{error}</div>}
      {uncertain && <Button variant="outline" size="xs" onClick={() => draft.allowNativeRetry()}>
        已核实未发送，允许重试
      </Button>}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="xs" variant="outline" disabled={!ready} onClick={() => void open(true)}>
          到原生聊天加附件
        </Button>
        <span className="min-w-0 flex-1 text-muted-foreground">{busy || '后续在原生聊天继续'}</span>
        <NativeChatComposerPrimaryButton aria-label="发送到原生聊天" disabled={!ready || !text.trim()}
          onClick={() => void open(false)}><ArrowUp className="size-4" /></NativeChatComposerPrimaryButton>
      </div>
    </div>
  )
}
