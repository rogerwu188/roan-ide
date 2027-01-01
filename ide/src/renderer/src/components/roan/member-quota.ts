import { useEffect, useRef, useSyncExternalStore } from 'react'
import type { MemberQuota } from '../../../../shared/roan/member-quota'

type Balance = {
  owner: string
  quota: MemberQuota | null
  nextRead: number
  rejectedAt?: number
  pending?: boolean
  queued?: 'turn' | 'ordinary'
  timer?: ReturnType<typeof setTimeout>
}
let balance: Balance | undefined
const listeners = new Set<() => void>()

function notify() {
  for (const listener of listeners) {
    listener()
  }
}

async function read(current: Balance, afterTurn: boolean) {
  if (!window.api?.roan?.getMemberQuota) {
    return
  }
  const rejectedAt = current.rejectedAt
  current.pending = true
  try {
    const result = await window.api.roan.getMemberQuota(current.owner, afterTurn)
    if (!result || balance !== current) {
      return
    }
    current.nextRead = result.nextRead
    if (current.rejectedAt === rejectedAt && (!rejectedAt || result.updatedAt >= rejectedAt)) {
      current.quota = result.quota
      current.rejectedAt = undefined
      notify()
    }
  } catch {
    // Reads are display only. Keep the last good snapshot.
  } finally {
    current.pending = false
    const queued = current.queued
    current.queued = undefined
    if (balance === current && queued && listeners.size) {
      refresh(queued === 'turn')
    }
  }
}

// One read for every open chat and the account menu. A turn supersedes an ordinary cooldown.
function refresh(afterTurn = false) {
  const current = balance
  if (!current) {
    return
  }
  if (current.pending) {
    current.queued = afterTurn ? 'turn' : (current.queued ?? 'ordinary')
    return
  }
  const delay = current.nextRead - Date.now()
  if (!afterTurn && delay > 0) {
    current.timer ??= setTimeout(() => {
      current.timer = undefined
      if (balance === current && listeners.size) {
        refresh()
      }
    }, delay)
    return
  }
  clearTimeout(current.timer)
  current.timer = undefined
  void read(current, afterTurn)
}

let interval: ReturnType<typeof setInterval> | undefined
function onFocus() {
  refresh()
}
function pollForeground() {
  if (!document.hidden && document.hasFocus()) {
    refresh()
  }
}

function subscribe(listener: () => void) {
  if (!listeners.size) {
    window.addEventListener('focus', onFocus)
    document.addEventListener('visibilitychange', pollForeground)
    interval = setInterval(pollForeground, 60_000)
  }
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
    if (!listeners.size) {
      window.removeEventListener('focus', onFocus)
      document.removeEventListener('visibilitychange', pollForeground)
      clearInterval(interval)
      if (balance) {
        clearTimeout(balance.timer)
        balance.timer = undefined
      }
    }
  }
}

export function markQuotaExhausted(owner: string) {
  if (!balance || balance.owner !== owner) {
    return
  }
  balance.rejectedAt = Date.now()
  balance.quota = { remaining: '0.00', state: 'exhausted' }
  notify()
  refresh(true)
}

function inactive() {
  return () => {}
}

export function useMemberQuota(owner: string | undefined, working = false) {
  const previous = useRef<{ owner?: string; working: boolean } | null>(null)
  useEffect(() => {
    if (owner) {
      if (balance?.owner !== owner) {
        clearTimeout(balance?.timer)
        balance = { owner, quota: null, nextRead: 0 }
        refresh()
      } else if (previous.current?.owner === owner && previous.current.working && !working) {
        refresh(true)
      } else if (
        previous.current?.owner !== owner &&
        !balance.pending &&
        balance.nextRead <= Date.now()
      ) {
        refresh()
      }
    }
    previous.current = { owner, working }
  }, [owner, working])
  return useSyncExternalStore(owner ? subscribe : inactive, () =>
    balance && balance.owner === owner ? balance.quota : null
  )
}
