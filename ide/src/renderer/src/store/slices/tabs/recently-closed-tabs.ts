import type { ClosedChatTabSnapshot } from './recently-closed-chat-tabs'
import type { StateCreator } from 'zustand'
import type { AppState } from '../../types'

export type RecentlyClosedTabKind = 'terminal' | 'browser' | 'editor' | 'chat'

// Cross-type history exceeds per-type cap 10; drained snapshot kinds are skipped on pop.
const MAX_RECENT_CLOSED_TAB_KINDS = 30

export function pushRecentlyClosedTabKind(
  map: Record<string, RecentlyClosedTabKind[]> | undefined,
  worktreeId: string,
  kind: RecentlyClosedTabKind,
  count = 1
): Record<string, RecentlyClosedTabKind[]> {
  // No-op pushes preserve identity for unrelated subscribers, like closeTab unread maps.
  if (count <= 0) {
    return map ?? {}
  }
  // Thousands of close-all entries beyond history cap cannot affect reopen order.
  const retainedCount = Math.min(count, MAX_RECENT_CLOSED_TAB_KINDS)
  return {
    ...map,
    [worktreeId]: [
      ...(Array(retainedCount).fill(kind) as RecentlyClosedTabKind[]),
      ...(map?.[worktreeId] ?? [])
    ].slice(0, MAX_RECENT_CLOSED_TAB_KINDS)
  }
}

export type RecentlyClosedTabsSlice = {
  /** Newest-first close order across the terminal/browser/editor reopen stacks
   *  so Cmd+Shift+T pops true cross-type MRU (Chrome/Ghostty semantics). */
  recentlyClosedTabKindsByWorktree: Record<string, RecentlyClosedTabKind[]>
  recentlyClosedChatTabsByWorktree: Record<string, ClosedChatTabSnapshot[]>
  recordClosedChatTab: (id: string, chat: ClosedChatTabSnapshot) => void
  reopenClosedTab: (worktreeId: string) => boolean
}

export const createRecentlyClosedTabsSlice: StateCreator<
  AppState,
  [],
  [],
  RecentlyClosedTabsSlice
> = (set, get) => ({
  recentlyClosedTabKindsByWorktree: {},
  recentlyClosedChatTabsByWorktree: {},
  recordClosedChatTab: (id, chat) =>
    set((s) => ({
      recentlyClosedTabKindsByWorktree: pushRecentlyClosedTabKind(
        s.recentlyClosedTabKindsByWorktree,
        id,
        'chat'
      ),
      recentlyClosedChatTabsByWorktree: {
        ...s.recentlyClosedChatTabsByWorktree,
        [id]: [chat, ...(s.recentlyClosedChatTabsByWorktree[id] ?? [])].slice(0, 10)
      }
    })),

  reopenClosedTab: (worktreeId) => {
    // Kind entries can outlive tighter/deduped snapshots; skip drained kinds, bounded by one shift per entry.
    for (;;) {
      let kind: RecentlyClosedTabKind | undefined
      set((s) => {
        const kinds = s.recentlyClosedTabKindsByWorktree[worktreeId] ?? []
        kind = kinds[0]
        if (!kind) {
          return s
        }
        return {
          recentlyClosedTabKindsByWorktree: {
            ...s.recentlyClosedTabKindsByWorktree,
            [worktreeId]: kinds.slice(1)
          }
        }
      })
      if (!kind) {
        return false
      }
      if (kind === 'chat') {
        const state = get()
        const [chat, ...rest] = state.recentlyClosedChatTabsByWorktree[worktreeId] ?? []
        if (!chat) {
          continue
        }
        set({
          recentlyClosedChatTabsByWorktree: {
            ...state.recentlyClosedChatTabsByWorktree,
            [worktreeId]: rest
          }
        })
        if (
          state.unifiedTabsByWorktree[worktreeId]?.some(
            (tab) =>
              tab.contentType === 'agent-session' &&
              tab.entityId === chat.sessionId &&
              tab.executionHostId === chat.executionHostId
          )
        ) {
          continue
        }
        void import('@/components/terminal/tab-lifecycle/reopen-closed-chat-tab').then(
          async ({ reopenClosedChatTab }) => {
            const result = await reopenClosedChatTab(worktreeId, chat)
            if (result === 'superseded' || result === 'failed') {
              get().recordClosedChatTab(worktreeId, chat)
            }
            if (result === 'gone') {
              get().reopenClosedTab(worktreeId)
            }
          }
        )
        return true
      }
      const reopened =
        kind === 'terminal'
          ? get().reopenClosedTerminalTab(worktreeId)
          : kind === 'browser'
            ? get().reopenClosedBrowserTab(worktreeId) !== null
            : get().reopenClosedEditorTab(worktreeId)
      if (reopened) {
        return true
      }
    }
  }
})
