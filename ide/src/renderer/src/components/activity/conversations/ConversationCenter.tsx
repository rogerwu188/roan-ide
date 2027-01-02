import { createNonSecureContextUuid } from '../../../../../shared/identifiers/non-secure-context-uuid'
import React, { useEffect, useState, useRef } from 'react'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { useTranslate } from '@/i18n/use-translate'
import { activateAiVaultStructuredSession } from '@/lib/agent-session/open/activate-ai-vault-structured-session'
import { findKnownWorktreeById } from '@/store/slices/worktrees/listing/detected-worktree-meta'
import { useAiVaultSessionDeleteAction } from '../../right-sidebar/ai-vault/session-actions/ai-vault-session-delete-action'
import { refreshAiVaultSessionList } from '../../right-sidebar/ai-vault/scanning/ai-vault-session-list-request'
import { useAllAgentPaneThreads } from '../threads/use-agent-pane-threads'
import { useAgentPaneThreadsDefaultHostId } from '../threads/use-agent-pane-thread-store-data'
import {
  activityThreadRowCopy,
  threadAgentStateLabel
} from '../threads/activity-thread-presentation'
import { useActivityThreadActionBindings } from '../thread-list/use-activity-thread-action-bindings'
import { chatPaneKeySessionId } from '../../../../../shared/agent-session/view/chat-pane-address'
import { getWorktreeExecutionHostId } from '../../../../../shared/execution-host/execution-host'
import { isBotGroupMemberSession } from '../../../../../shared/bots/bot-group'
import type { AiVaultSession } from '../../../../../shared/ai-vault/contracts/ai-vault-types'
import { ConversationList, type ChatRow } from './ConversationList'
import { markKey, useMarks, changeMark } from './dispositions'
const rowId = (host: string, id: string) => JSON.stringify([host, id])

export default function ConversationCenter({
  owner,
  close,
  focus
}: {
  owner?: string
  close: () => void
  focus: string
}): React.JSX.Element {
  const t = useTranslate()
  const key = markKey(owner)
  const marks = useMarks(key)
  const { storeData, allThreads } = useAllAgentPaneThreads({ inbox: true })
  const defaultHost = useAgentPaneThreadsDefaultHostId()
  const { selectThread, markThreadRead } = useActivityThreadActionBindings({
    visibleThreads: allThreads,
    markAllReadThreads: allThreads,
    acknowledgeAgents: storeData.acknowledgeAgents,
    unacknowledgeAgents: storeData.unacknowledgeAgents
  })
  const [history, setHistory] = useState<AiVaultSession[]>([])
  const [failed, setFailed] = useState(false)
  const [busy, setBusy] = useState(false)
  const seq = useRef(0)
  async function refresh({ force = false } = {}) {
    const token = ++seq.current
    setBusy(true)
    setFailed(false)
    try {
      const result = await refreshAiVaultSessionList(
        { scopePaths: [], executionHostScope: 'all', sessionLimit: 'unlimited' },
        { requestToken: createNonSecureContextUuid(), poll: true, force }
      )
      if (seq.current === token && !result.cancelled) {
        setHistory(result.sessions)
      }
    } catch {
      if (seq.current === token) {
        setFailed(true)
      }
    } finally {
      if (seq.current === token) {
        setBusy(false)
      }
    }
  }
  useEffect(() => {
    void refresh()
  }, [])
  const remove = useAiVaultSessionDeleteAction({
    refresh,
    onDeleted: (s) => {
      if (s.structuredSession) {
        changeMark(key, rowId(s.executionHostId, s.structuredSession.sessionId))
      }
      setHistory((prev) => prev.filter((a) => a !== s))
    }
  })
  const rows = new Map<string, ChatRow>()
  for (const session of history) {
    const chat = session.structuredSession
    if (!chat || isBotGroupMemberSession(chat.sessionId)) {
      continue
    }
    const id = rowId(session.executionHostId, chat.sessionId)
    const worktree = findKnownWorktreeById(storeData, chat.workspaceId, session.executionHostId)
    const updated = Date.parse(session.updatedAt ?? session.modifiedAt) || 0
    if ((rows.get(id)?.updated ?? -1) > updated) {
      continue
    }
    rows.set(id, {
      id,
      updated,
      title: session.title,
      project: worktree?.displayName || worktree?.path,
      open: () => {
        close()
        void activateAiVaultStructuredSession(session)
      },
      remove: worktree ? undefined : () => void remove(session)
    })
  }
  for (const thread of allThreads) {
    const session = chatPaneKeySessionId(thread.paneKey)
    if (!session || isBotGroupMemberSession(session)) {
      continue
    }
    const host = getWorktreeExecutionHostId(thread.worktree, thread.repo ?? undefined, defaultHost)
    const id = rowId(host, session)
    const previous = rows.get(id)
    const copy = activityThreadRowCopy(thread, t)
    rows.set(id, {
      id,
      title: copy.taskTitle,
      project: thread.repo?.displayName || previous?.project,
      status: threadAgentStateLabel(thread, t),
      live: !!thread.currentAgentState,
      updated: Math.max(thread.latestTimestamp, previous?.updated ?? 0),
      open: () => {
        close()
        markThreadRead(thread)
        selectThread(thread)
      },
      remove: thread.repo || thread.currentAgentState ? undefined : previous?.remove
    })
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) {
          close()
        }
      }}
    >
      <DialogContent
        aria-describedby={undefined}
        className="flex max-h-[80vh] flex-col sm:max-w-2xl"
      >
        <DialogTitle>{t('activityChats.chats', 'Conversations')}</DialogTitle>
        <ConversationList
          rows={[...rows.values()]}
          marks={marks}
          change={(row, wake) =>
            changeMark(
              key,
              row.id,
              wake === undefined ? undefined : { updated: Math.max(row.updated, Date.now()), wake }
            )
          }
          busy={busy}
          failed={failed}
          refresh={() => void refresh({ force: true })}
          focus={focus}
        />
      </DialogContent>
    </Dialog>
  )
}
