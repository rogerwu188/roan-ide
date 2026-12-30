import { useTranslate } from '@/i18n/use-translate'
import React, { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ArrowUp } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { RoanDictationButton } from './RoanDictationButton'
import { ExecutionSummary } from './ExecutionSummary'
import { parseWslUncPath } from '../../../../shared/file-access/wsl-paths'
import { canRunRoanNative } from '../../../../shared/roan/execution-policy'
import { NativeChatComposerPrimaryButton } from '../native-chat/composer/controls/NativeChatComposerPrimaryButton'
import type { TuiAgent } from '../../../../shared/agent-launch/catalog/tui-agent'
import { type ChatDraft, sendOnEnter } from './project-chat'
import {
  sameDestination,
  type CheckedTarget,
  type Destination,
  type NativeMode
} from './execution-target'
import { getRoanAuthState, useRoanAuth } from './roan-auth-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

import type * as NativeExecution from './native-execution'
type Native = typeof NativeExecution
type Row = { target: Destination; agents: TuiAgent[] }

// Rapid location switches can mount a second composer before the first import
// settles. Share only that import, never a host list, account or admission.
let loading: Promise<Native> | undefined
function loadNative(): Promise<Native> {
  loading ??= import('./native-execution').finally(() => {
    loading = undefined
  })
  return loading
}

export function NativeComposer({
  mode,
  draft,
  enabled,
  current
}: {
  mode: NativeMode
  draft: ChatDraft
  enabled: boolean
  current: () => boolean
}): React.JSX.Element {
  const t = useTranslate()

  const { busy, text, error, uncertain } = useSyncExternalStore(draft.subscribe, draft.snapshot)
  const [rows, setRows] = useState<Row[]>([])
  const [index, setIndex] = useState(-1)
  const [agent, setAgent] = useState<TuiAgent>()
  const [checked, setChecked] = useState<CheckedTarget | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [notice, setNotice] = useState(t('roan.loadingWorkspace', 'Loading workspace…'))
  const [refresh, setRefresh] = useState(0)
  const native = useRef<Native | null>(null)
  const message = useRef<HTMLTextAreaElement>(null)
  const alive = useRef(false)
  const row = rows[index]
  const { status } = useRoanAuth()
  const distro = mode === 'local' && row && parseWslUncPath(row.target.path)?.distro
  const route = {
    mode: distro ? ('wsl' as const) : mode,
    host: distro
      ? `WSL · ${distro}`
      : (row?.target.host ??
        (mode === 'local'
          ? t('roan.thisComputer', 'This computer')
          : t('roan.chooseAnSSHHost', 'Choose an SSH host'))),
    agent,
    status
  }
  const ready = Boolean(
    canRunRoanNative(status) &&
    enabled &&
    !busy &&
    !uncertain &&
    row &&
    checked &&
    confirmed &&
    checked.agent === agent &&
    sameDestination(row.target, checked)
  )
  useLayoutEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    let live = true
    setNotice(t('roan.loadingWorkspace', 'Loading workspace…'))
    setRows([])
    setIndex(-1)
    setAgent(undefined)
    setChecked(null)
    setConfirmed(false)
    native.current = null
    void loadNative()
      .then(async (bridge) => {
        if (!live) {
          return
        }
        const targets = await bridge.list(mode)
        if (!live) {
          return
        }
        const choices = targets.map((target) => ({ target, agents: bridge.agents(target) }))
        native.current = bridge
        setRows(choices)
        setNotice(
          choices.length
            ? ''
            : mode === 'ssh'
              ? t(
                  'roan.noSshFolderUsePool',
                  'No SSH folder is available for chat. Select ROAN compute pool to continue.'
                )
              : t(
                  'roan.noLocalFolderUsePool',
                  'No local folder is available for chat. Select ROAN compute pool to continue.'
                )
        )
      })
      .catch(() => {
        if (live) {
          setNotice(
            t(
              'roan.couldntLoadWorkspaceRefreshToRetry',
              'Couldn’t load workspace. Refresh to retry.'
            )
          )
        }
      })
    return () => {
      live = false
    }
  }, [mode, refresh])

  useEffect(() => {
    if (!row || !native.current) {
      return
    }
    let live = true
    if (!agent) {
      setNotice(
        row.agents.length
          ? ''
          : t(
              'roan.noNativeChatExecutorAvailableForThisFolder',
              'No native chat executor available for this folder.'
            )
      )
      return
    }
    setNotice(t('roan.checkingExecutionLocation', 'Checking execution location…'))
    void native.current
      .check(row.target, agent)
      .then((result) => {
        if (!live) {
          return
        }
        setChecked(result)
        setNotice(
          result
            ? ''
            : t(
                'roan.hostOrExecutorUnavailableRefreshAndSelectAgain',
                'Host or executor unavailable. Refresh and select again.'
              )
        )
      })
      .catch(() => {
        if (live) {
          setNotice(
            t(
              'roan.checkFailedVerifyTheConnectionAndFolder',
              'Check failed. Verify the connection and folder.'
            )
          )
        }
      })
    return () => {
      live = false
    }
  }, [row, agent])

  async function open(asDraft: boolean): Promise<void> {
    const bridge = native.current
    const valid = (): boolean =>
      alive.current && current() && getRoanUiState().panelOpen && getRoanUiState().tab === 'tasks'
    if (!bridge || !ready || !checked || !valid() || (!asDraft && !text.trim())) {
      return
    }
    const completed = await draft.openNative(async (prompt) => {
      const auth = await window.api.roan.getAuthStatus()
      if (
        !valid() ||
        !canRunRoanNative(auth) ||
        auth.reviewOwner !== draft.scope.expectedOwner ||
        auth.baseUrl !== getRoanAuthState().status?.baseUrl
      ) {
        return 'failed'
      }
      return bridge.launch(checked, prompt, asDraft, valid)
    })
    if (completed && valid()) {
      roanUi.closePanel()
    }
  }

  const control = 'min-w-0 max-w-full rounded-md border border-input bg-background p-1 text-xs'
  return (
    <div className="space-y-2 p-2 text-xs [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-1">
        <select
          className={`${control} flex-1`}
          aria-label={t('roan.hostAndFolder', 'Host and folder')}
          value={index}
          disabled={Boolean(busy)}
          onChange={(event) => {
            setIndex(Number(event.target.value))
            setAgent(undefined)
            setChecked(null)
            setConfirmed(false)
          }}
        >
          <option value={-1} disabled>
            {t('roan.chooseHostAndFolder', 'Choose host and folder')}
          </option>
          {rows.map(({ target }, i) => (
            <option key={i} value={i}>
              {target.host} · {target.path}
            </option>
          ))}
        </select>
        <Button
          size="xs"
          variant="outline"
          disabled={Boolean(busy)}
          onClick={() => setRefresh((n) => n + 1)}
        >
          {t('roan.refresh', 'Refresh')}
        </Button>
        <Button
          size="xs"
          variant="ghost"
          disabled={Boolean(busy)}
          onClick={() => roanUi.closePanel()}
        >
          {t('roan.openWorkspace', 'Open workspace')}
        </Button>
      </div>
      {row && (
        <>
          <div className="select-text">{row.target.path}</div>
          <div className="flex flex-wrap items-center gap-2">
            <select
              className={control}
              aria-label={t('roan.nativeChatExecutor', 'Native chat executor')}
              value={agent ?? ''}
              disabled={Boolean(busy)}
              onChange={(event) => {
                const value = event.target.value
                setAgent(row.agents.find((item) => item === value))
                setChecked(null)
                setConfirmed(false)
              }}
            >
              <option value="" disabled>
                {t('roan.chooseExecutor', 'Choose executor')}
              </option>
              {row.agents.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
            <span>
              {checked?.model
                ? t('roan.presetModel', 'Preset model {{value0}}', { value0: checked.model })
                : t('roan.modelUnconfirmed', 'Model unconfirmed')}
            </span>
          </div>
        </>
      )}
      {notice && (
        <div role="status" className="text-muted-foreground">
          {notice}
        </div>
      )}
      <ExecutionSummary {...route} />
      {checked && (
        <label className="flex items-start gap-2">
          <input
            type="checkbox"
            checked={confirmed}
            disabled={Boolean(busy)}
            onChange={(e) => setConfirmed(e.target.checked)}
          />
          {t('roan.useThisFolderFor', 'Use this folder for “')}
          {draft.scope.project}
          {t('roan.andStartANativeChat', '” and start a native chat')}
        </label>
      )}
      <Textarea
        ref={message}
        data-dictation-input=""
        rows={3}
        aria-label={t('roan.projectMessage', 'Project message')}
        value={text}
        readOnly={Boolean(busy)}
        placeholder={t(
          'roan.newNativeChatWithoutComputePoolHistory',
          'New native chat without compute pool history'
        )}
        className="max-h-44 resize-none"
        onChange={(event) => draft.edit(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.shiftKey) {
            event.stopPropagation()
            if (event.repeat) {
              event.preventDefault()
            }
            if (ready && sendOnEnter(event.nativeEvent)) {
              event.preventDefault()
              void open(false)
            }
          }
        }}
      />
      {error && (
        <div role="alert" className="text-destructive">
          {error}
        </div>
      )}
      {uncertain && (
        <Button variant="outline" size="xs" onClick={() => draft.allowNativeRetry()}>
          {t('roan.messageNotSentYouCanRetry', 'Message not sent. You can retry.')}
        </Button>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="xs" variant="outline" disabled={!ready} onClick={() => void open(true)}>
          {t('roan.addAttachmentsInNativeChat', 'Add attachments in native chat')}
        </Button>
        <RoanDictationButton input={message} disabled={Boolean(busy)} />
        <span className="min-w-0 flex-1 text-muted-foreground">
          {busy || t('roan.continueInNativeChat', 'Continue in native chat')}
        </span>
        <NativeChatComposerPrimaryButton
          aria-label={t('roan.sendToNativeChat', 'Send to native chat')}
          disabled={!ready || !text.trim()}
          onClick={() => void open(false)}
        >
          <ArrowUp className="size-4" />
        </NativeChatComposerPrimaryButton>
      </div>
    </div>
  )
}
