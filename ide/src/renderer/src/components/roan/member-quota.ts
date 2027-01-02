import { useEffect, useRef, useSyncExternalStore } from 'react'
import type { MemberQuota } from '../../../../shared/roan/member-quota'

/** What to show for the signed-in member. Loading and failed never stand for an allowance. */
export type QuotaReading = MemberQuota | { state: 'loading' } | { state: 'failed' }
const LOADING: QuotaReading = { state: 'loading' }
const FAILED: QuotaReading = { state: 'failed' }

type Balance = {
  owner: string
  failures: number
  retrying?: boolean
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
    if (balance !== current) {
      return
    }
    if (!result) {
      current.failures++
      notify()
      return
    }
    current.nextRead = result.nextRead
    if (!result.quota) {
      current.failures = result.failures
      notify()
      return
    }
    if (current.rejectedAt === rejectedAt && (!rejectedAt || result.updatedAt >= rejectedAt)) {
      current.quota = result.quota
      current.rejectedAt = undefined
      current.failures = 0
      notify()
    }
  } catch {
    // Reads are display only. Keep the last good snapshot.
    current.failures++
    notify()
  } finally {
    current.pending = false
    if (current.retrying) {
      current.retrying = false
      notify()
    }
    const queued = current.queued
    current.queued = undefined
    if (balance === current && queued && listeners.size) {
      refresh(queued === 'turn')
    }
  }
}

// One read for the status bar, every open chat and the account menu. A turn supersedes an ordinary cooldown.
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

/** A turn in any open chat ended, even if that chat is off screen. */
export function readQuotaAfterTurn(owner: string) {
  if (balance?.owner === owner && listeners.size) {
    refresh(true)
  }
}

export function retryMemberQuota(owner: string) {
  if (balance?.owner !== owner) {
    return
  }
  balance.retrying = true
  notify()
  refresh(true)
}

function currentReading(owner: string): QuotaReading {
  if (balance?.owner !== owner) {
    return LOADING
  }
  // One miss can be a blip. A second in a row is worth telling the member about.
  return balance.quota ?? (balance.failures > 1 && !balance.retrying ? FAILED : LOADING)
}

function inactive() {
  return () => {}
}

export function useMemberQuota(owner: string | undefined, working = false): QuotaReading | null {
  const previous = useRef<{ owner?: string; working: boolean } | null>(null)
  useEffect(() => {
    if (owner) {
      if (balance?.owner !== owner) {
        clearTimeout(balance?.timer)
        balance = { owner, failures: 0, quota: null, nextRead: 0 }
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
    owner ? currentReading(owner) : null
  )
}
