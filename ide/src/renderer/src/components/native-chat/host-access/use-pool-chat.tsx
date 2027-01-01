import { markQuotaExhausted } from '@/components/roan/member-quota'
import { useCallback, useMemo } from 'react'
import { basename } from '@/lib/path'
import { useTranslate } from '@/i18n/use-translate'
import { PoolChatView } from '@/components/roan/PoolChatView'
import {
  getPoolChat,
  poolResultPending,
  poolTaskActive,
  sendToPool,
  stopPoolTask,
  usePoolChatState
} from '@/components/roan/pool-chat'
import {
  getRoanAuthState,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { useAppStore } from '@/store/index'
import { getResolvedExecutionHostIdForWorktree } from '@/lib/workspace/ownership/resolved-worktree-execution-host'
import { findIndexedWorktreeOwner } from '@/lib/workspace/ownership/worktree-runtime-owner-index'
import { isPoolChat } from '../../../../../shared/roan/execution-policy'
import type { NativeChatMessage } from '../../../../../shared/native-chat/native-chat-types'
import type { NativeChatComposerNotice } from '../composer/controls/native-chat-composer-notice'
import { useNativeChatComposerError } from '../composer/controls/use-native-chat-composer-notice'
import type { NativeChatStructuredComposerTransport } from '../composer/submit/native-chat-structured-composer-transport'

const NO_CAUSES = {
  working: false,
  prompt: false,
  background: false,
  sending: false,
  retry: false
} as const

const NO_OPTIONS: NativeChatStructuredComposerTransport['optionsSurface'] = {
  getSnapshot: () => [],
  setOption: async () => ({ snapshot: [] }),
  invokeAction: async () => ({ snapshot: [] }),
  subscribe: () => () => {}
}

const ADAPTERS = { claude: 'claude_code', codex: 'codex' } as const

export type PoolChatPane = {
  transport: NativeChatStructuredComposerTransport
  notices: NativeChatComposerNotice[]
  stopControls: { isWorking: boolean; isStopping: boolean; onStop: () => void }
  /** The pool conversation, once this tab has one. */
  view: React.JSX.Element | null
  sendingRow: React.JSX.Element | null
  quotaRefusal?: string
}

/** Only legacy sites need the task transport. Live approvals and turns use the native session. */
export function usePoolChat({
  local,
  agent,
  scope,
  worktreeId,
  worktreePath,
  messages
}: {
  local: boolean
  agent: string
  /** The composer's draft scope, which also identifies the tab's conversation. */
  scope: string
  worktreeId?: string
  worktreePath?: string
  messages: readonly NativeChatMessage[]
}): PoolChatPane | null {
  const t = useTranslate()
  const { status, pool } = useRoanAuth()
  const tab = useMemo(
    () => ({ owner: status?.reviewOwner ?? '', tab: scope }),
    [status?.reviewOwner, scope]
  )
  const state = usePoolChatState(tab)
  const { composerError, reportComposerError } = useNativeChatComposerError(NO_CAUSES, scope)
  const chat = state.chat?.owner === status?.reviewOwner ? state.chat : undefined
  const active = !!chat && poolTaskActive(state)
  const waiting = !!chat && poolResultPending(state)
  const sending = state.sending === true

  const send = useCallback(async (): Promise<{ accepted: boolean; error: string | null }> => {
    const auth = getRoanAuthState()
    if (auth.loading) {
      return {
        accepted: false,
        error: t('roan.checkingExecutionPermissions', 'Checking execution permissions…')
      }
    }
    if (!roanAuthIsConnected(auth.status)) {
      roanUi.openLogin()
      return { accepted: false, error: null }
    }
    if (auth.pool?.mode !== 'tasks' || !isPoolChat(agent, 'local', auth.status)) {
      return { accepted: false, error: null }
    }
    const store = useAppStore.getState()
    const hostId = worktreeId ? getResolvedExecutionHostIdForWorktree(store, worktreeId) : null
    if (!worktreeId || !worktreePath || hostId !== 'local') {
      return {
        accepted: false,
        error: t(
          'roan.poolLocalFolderOnly',
          'The compute pool can only work on code in a folder on this computer.'
        )
      }
    }
    const repoId = findIndexedWorktreeOwner(store.worktreesByRepo, worktreeId)?.repoId
    const repo = store.repos.find((row) => row.id === repoId)
    const error = await sendToPool({
      scope: tab,
      local: {
        key: repo?.path ?? worktreePath,
        name: repo?.displayName || basename(repo?.path ?? worktreePath),
        path: worktreePath
      },
      adapter: ADAPTERS[agent as keyof typeof ADAPTERS],
      handoff: async (withHistory) => {
        const { poolHandoff } = await import('./pool-handoff')
        return poolHandoff({
          agent,
          scope,
          worktreeId,
          hostId,
          messages: withHistory ? messages : []
        })
      }
    })
    if (getPoolChat(tab).quotaRefusal) {
      markQuotaExhausted(tab.owner)
      return { accepted: false, error: null }
    }
    return { accepted: error === null, error }
  }, [agent, messages, scope, tab, t, worktreeId, worktreePath])

  const transport = useMemo(
    (): NativeChatStructuredComposerTransport => ({
      capturePresentation: () => () => true,
      dispatchCommand: async () => ({ handled: true, ...(await send()) }),
      send: async () => {
        const { accepted, error } = await send()
        if (error) {
          reportComposerError(error)
        }
        return accepted
      },
      sendOut: sending,
      ...(active
        ? {
            sendBlockedReason: t(
              'roan.poolReplyRunning',
              'Wait for the current reply, or stop it, before sending.'
            )
          }
        : waiting
          ? {
              sendBlockedReason: t(
                'roan.workspaceWaiting',
                'Waiting for the code changes from the last reply…'
              )
            }
          : {}),
      optionsSurface: NO_OPTIONS,
      optionSnapshot: [],
      onError: reportComposerError,
      runtime: 'local',
      sessionId: scope,
      worktreeId,
      attachmentStagingScope: scope,
      runtimeEnvironmentId: null
    }),
    [active, reportComposerError, scope, send, sending, t, waiting, worktreeId]
  )
  const notices = useMemo(
    (): NativeChatComposerNotice[] =>
      composerError ? [{ key: 'composer-error', kind: 'error', ...composerError }] : [],
    [composerError]
  )
  if (!local || !isPoolChat(agent, 'local', status) || pool?.mode !== 'tasks') {
    return null
  }
  return {
    transport,
    notices,
    stopControls: {
      isWorking: active,
      isStopping: state.stopping === true,
      onStop: () => void stopPoolTask(tab).then((error) => error && reportComposerError(error))
    },
    view: chat ? (
      <PoolChatView
        key={tab.owner}
        chat={chat}
        state={state}
        draftScope={tab}
        worktreePath={worktreePath}
      />
    ) : null,
    quotaRefusal: state.quotaRefusal,
    sendingRow: sending ? (
      <div role="status" className="shrink-0 px-4 py-2 text-xs text-muted-foreground">
        {t('roan.sending548', 'Sending…')}
      </div>
    ) : null
  }
}
