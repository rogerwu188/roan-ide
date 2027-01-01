import { CHAT_KEY } from './chat-site'
import { useSyncExternalStore } from 'react'
import { translate } from '@/i18n/i18n'
import type { RoanTaskDetail, RoanWorkspaceApplied } from '../../../../shared/roan/types'
import { readWorkspaceResult, taskEnded } from '../../../../shared/roan/workspace-result'
import type { Scope } from './project-chat'
import { getRoanAuthState } from './roan-auth-state'

/** A compute pool conversation held by a native chat tab, keyed by the tab's draft scope. */
export type PoolTab = { owner: string; tab: string }
export type PoolChat = { owner: string; project: string; taskId: string }
export type PoolChatState = {
  chat?: PoolChat
  task?: RoanTaskDetail
  loadFailed?: boolean
  quotaRefusal?: string
  sending?: boolean
  stopping?: boolean
  /** The server refused to continue this conversation, so the next message starts another. */
  closed?: boolean
}
export type PoolResultState = {
  busy?: boolean
  applied?: RoanWorkspaceApplied
  error?: string
  /** The site no longer has the file. */
  gone?: boolean
}

export { CHAT_KEY }
const chats = new Map<string, PoolChatState>()
const sending = new Map<string, string>()
export const results = new Map<string, PoolResultState>()
export const applying = new Map<string, Promise<void>>()
const listeners = new Set<() => void>()
export const NO_RESULT: PoolResultState = {}
// The site settles a cancelled task's code within 15 minutes.
const RESULT_WAIT_MS = 15 * 60_000
const waitingSince = new Map<string, number>()

function notify(): void {
  for (const listener of listeners) {
    listener()
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function readSaved<T>(key: string): T | undefined {
  try {
    return (JSON.parse(window.localStorage.getItem(key) ?? 'null') as T | null) ?? undefined
  } catch {
    return undefined
  }
}

export function save(key: string, value: unknown): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // Without storage the conversation still works until the window closes.
  }
}

export function tabKey(scope: PoolTab): string {
  return JSON.stringify([scope.owner, scope.tab])
}

export function resultKey(owner: string, taskId: string): string {
  return JSON.stringify([owner, taskId])
}

export function currentOwner(owner: string): boolean {
  return !!owner && getRoanAuthState().status?.reviewOwner === owner
}

export function getPoolChat(scope: PoolTab): PoolChatState {
  const key = tabKey(scope)
  let state = chats.get(key)
  if (!state) {
    const stored = readSaved<PoolChat>(CHAT_KEY + key)
    const chat = stored ?? readSaved<PoolChat>(CHAT_KEY + scope.tab)
    state = chat?.owner && chat.owner === scope.owner && chat.project && chat.taskId ? { chat } : {}
    chats.set(key, state)
  }
  return state
}

export function usePoolChatState(scope: PoolTab): PoolChatState {
  return useSyncExternalStore(subscribe, () => getPoolChat(scope))
}

export function usePoolResult(owner: string, taskId: string): PoolResultState {
  return useSyncExternalStore(subscribe, () => results.get(resultKey(owner, taskId)) ?? NO_RESULT)
}

export function update(scope: PoolTab, patch: Partial<PoolChatState>): void {
  const key = tabKey(scope)
  if (patch.sending) sending.set(key, scope.owner)
  if (patch.sending === false) sending.delete(key)
  chats.set(key, { ...getPoolChat(scope), ...patch })
  notify()
}

export async function refreshPoolTask(scope: PoolTab, taskId: string): Promise<void> {
  if (!currentOwner(scope.owner)) {
    return
  }
  const res = await window.api.roan.getTask(taskId).catch(() => undefined)
  if (!currentOwner(scope.owner) || getPoolChat(scope).chat?.taskId !== taskId) {
    return
  }
  const task = res?.ok && res.task?.id === taskId ? res.task : undefined
  update(scope, task ? { task, loadFailed: false } : { loadFailed: true })
}

/** Returns why the task could not be cancelled, or null. */
export async function stopPoolTask(scope: PoolTab): Promise<string | null> {
  const { chat, stopping } = getPoolChat(scope)
  if (!chat || stopping || !currentOwner(chat.owner)) {
    return null
  }
  update(scope, { stopping: true })
  try {
    const res = await window.api.roan.cancelTask(chat.taskId).catch(() => undefined)
    await refreshPoolTask(scope, chat.taskId)
    return res?.ok ? null : res?.errorMsg || translate('roan.couldntCancel', 'Couldn’t cancel')
  } finally {
    update(scope, { stopping: false })
  }
}

/** Writes a finished task's code to the folder. The main process writes each result only once. */
export function applyPoolResult(
  scope: Scope,
  taskId: string,
  worktreePath: string,
  readOnly: boolean
): Promise<void> {
  if (!currentOwner(scope.expectedOwner)) {
    return Promise.resolve()
  }
  const key = resultKey(scope.expectedOwner, taskId)
  const running = applying.get(key)
  if (running) {
    return running
  }
  results.set(key, { busy: !readOnly })
  notify()
  const run = window.api.roan
    .applyWorkspace({
      expectedOwner: scope.expectedOwner,
      project: scope.project,
      taskId,
      worktreePath,
      readOnly
    })
    .catch(() => undefined)
    .then((res) => {
      results.set(
        key,
        res?.ok
          ? { applied: res.applied }
          : {
              gone: res?.errorCode === 'WORKSPACE_RESULT_GONE',
              error:
                res?.errorMsg ||
                translate(
                  'roan.workspaceApplyFailed',
                  'Couldn’t write the changes to your local folder. Try again.'
                )
            }
      )
      applying.delete(key)
      notify()
    })
  applying.set(key, run)
  return run
}

export function hasRunningTaskChat(owner: string) {
  return (
    Array.from(sending.values()).includes(owner) ||
    Array.from(chats.values()).some((state) => state.chat?.owner === owner && poolTaskActive(state))
  )
}

export function poolTaskActive(state: PoolChatState): boolean {
  return !!state.chat && (state.task ? !taskEnded(state.task) : !state.loadFailed)
}

/** The task ended and its code is still on the way. A cancelled task sends it some time later. */
export function poolResultPending({ chat, task }: PoolChatState): boolean {
  if (!chat || !task || readWorkspaceResult(task)?.state !== 'pending') {
    return false
  }
  const key = resultKey(chat.owner, task.id)
  const since = waitingSince.get(key) ?? Date.now()
  waitingSince.set(key, since)
  return Date.now() - since < RESULT_WAIT_MS
}
