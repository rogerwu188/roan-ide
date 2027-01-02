import { useEffect, useSyncExternalStore } from 'react'
import type { ChatSite, RoanAuthStatus } from '../../../../shared/roan/auth-types'
import { structuredAgentSessionDraftScopeKey } from '../native-chat/drafts/native-chat-draft-scope'
import { translate } from '@/i18n/i18n'
import { readQuotaAfterTurn } from './member-quota'

const sites = new Map<string, ChatSite>()
const checked = new Map<string, string | undefined>()
const listeners = new Set<() => void>()
let auth: RoanAuthStatus | null = null

function notify() {
  for (const listener of listeners) {
    listener()
  }
}

export function subscribeChatSites(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function setChatAuth(status: RoanAuthStatus | null) {
  const changed = auth?.reviewOwner !== status?.reviewOwner || auth?.baseUrl !== status?.baseUrl
  auth = status
  if (changed) {
    checked.clear()
    taskSites.clear()
    notify()
  }
}

export function rememberChatSite(id: string, site: ChatSite) {
  const previous = sites.get(id)
  if (previous?.owner === site.owner && previous.name === site.name) {
    return
  }
  sites.set(id, site)
  notify()
}

export function lookupChatSite(id: string, providerId?: string) {
  if (!auth?.reviewOwner || sites.has(id) || !window.api?.roan?.chatSite) {
    return
  }
  if (checked.has(id) && (!providerId || checked.get(id) === providerId)) {
    return
  }
  checked.set(id, providerId)
  void window.api.roan
    .chatSite(id, providerId)
    .then((site) => {
      if (site && !sites.has(id)) {
        rememberChatSite(id, site)
      }
    })
    .catch(() => {
      checked.delete(id)
    })
}

const working = new Set<string>()
export function setLiveActivity(id: string, active: boolean) {
  if (active) {
    working.add(id)
  } else if (working.delete(id)) {
    const owner = sites.get(id)?.owner
    if (owner) {
      readQuotaAfterTurn(owner)
    }
  }
}

export function hasRunningLiveChat(owner: string) {
  for (const id of working) {
    if (sites.get(id)?.owner === owner) {
      return true
    }
  }
  return false
}

export const CHAT_KEY = 'roan.pool-chat.v1.'
const taskSites = new Map<string, ChatSite | null>()
function taskSite(tab: string) {
  if (!taskSites.has(tab)) {
    taskSites.set(tab, readTaskSite(tab) ?? null)
  }
  return taskSites.get(tab)
}

function readTaskSite(tab: string): ChatSite | undefined {
  try {
    const saved = (suffix: string) =>
      JSON.parse(window.localStorage.getItem(CHAT_KEY + suffix) ?? 'null')
    const legacy = saved(tab)?.owner
    if (
      auth?.reviewOwner &&
      (legacy === auth.reviewOwner ||
        saved(JSON.stringify([auth.reviewOwner, tab]))?.owner === auth.reviewOwner)
    ) {
      return
    }
    const account = auth?.accounts?.find(
      (a) => saved(JSON.stringify([a.owner, tab]))?.owner === a.owner || legacy === a.owner
    )
    if (account) {
      return { owner: account.owner, name: account.siteName || new URL(account.baseUrl).host }
    }
  } catch {
    // Unavailable storage leaves only in-memory bindings.
  }
  return undefined
}

export function otherChatSite(id: string, tab = structuredAgentSessionDraftScopeKey(id)) {
  const owner = auth?.reviewOwner
  if (!owner) {
    return
  }
  const site = sites.get(id) ?? taskSite(tab)
  if (!site || site.owner === owner) {
    return
  }
  const account = auth?.accounts?.find((a) => a.owner === site.owner)
  return account?.siteName || site.name
}

export function otherSiteText(site: string, t = translate) {
  return t('roan.chatOtherSite', 'Belongs to {{site}}. Switch back to continue.', { site })
}

export function useOtherChatSite(sessionId?: string, tab?: string) {
  const owner = useSyncExternalStore(subscribeChatSites, () => auth?.reviewOwner)
  useEffect(() => {
    if (owner && sessionId) {
      lookupChatSite(sessionId)
    }
  }, [sessionId, owner])
  return useSyncExternalStore(subscribeChatSites, () =>
    sessionId || tab ? otherChatSite(sessionId ?? tab!, tab) : undefined
  )
}
