import { useSyncExternalStore } from 'react'
import { parseRoanTimestamp, utcDay } from '../../../../shared/roan/utc-time'

const listeners = new Set<() => void>()
let timer: number | undefined
function subscribe(update: () => void) {
  listeners.add(update)
  timer ??= window.setInterval(() => listeners.forEach((fn) => fn()), 1000)
  return () => {
    listeners.delete(update)
    if (!listeners.size) {
      window.clearInterval(timer)
      timer = undefined
    }
  }
}
const noClock = () => () => {}
const now = () => Math.floor(Date.now() / 1000) * 1000
const today = () => utcDay(Date.now())

export function useUtcDay() {
  return useSyncExternalStore(subscribe, today)
}

export function useRunClock(live: boolean) {
  return useSyncExternalStore(live ? subscribe : noClock, now)
}

export function useExpired(expiresAt?: string) {
  const deadline = parseRoanTimestamp(expiresAt)
  return useSyncExternalStore(
    Number.isFinite(deadline) ? subscribe : noClock,
    () => Date.now() >= deadline
  )
}
