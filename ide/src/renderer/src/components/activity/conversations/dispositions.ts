import { useMemo, useSyncExternalStore } from 'react'

export type Disposition = { updated: number; wake: number | null }
export type Marks = Record<string, Disposition>
const change = 'roan:chat-marks-changed'

function marksSnapshot(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function parseMarks(raw: string | null): Marks {
  try {
    const parsed: unknown = JSON.parse(raw ?? '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {}
    }
    return Object.fromEntries(
      Object.entries(parsed).filter(
        ([, m]) => m && Number.isFinite(m.updated) && (m.wake === null || Number.isFinite(m.wake))
      )
    )
  } catch {
    return {}
  }
}

export function readMarks(key: string): Marks {
  return parseMarks(marksSnapshot(key))
}

export function changeMark(key: string, id: string, value?: Disposition): void {
  const next = readMarks(key)
  if (value) {
    next[id] = value
  } else {
    delete next[id]
  }
  localStorage.setItem(key, JSON.stringify(next))
  window.dispatchEvent(new Event(change))
}

function subscribe(update: () => void) {
  window.addEventListener(change, update)
  window.addEventListener('storage', update)
  return () => {
    window.removeEventListener(change, update)
    window.removeEventListener('storage', update)
  }
}

export function useMarks(key: string): Marks {
  const raw = useSyncExternalStore(
    subscribe,
    () => marksSnapshot(key),
    () => null
  )
  return useMemo(() => parseMarks(raw), [raw])
}

export function markKey(owner?: string): string {
  return `roan.conversations.v1.${owner ?? 'local'}`
}
export function groupOf(
  mark: Disposition | undefined,
  updated: number,
  now: number
): 'chats' | 'later' | 'done' {
  if (!mark) {
    return 'chats'
  }
  if (mark.wake !== null) {
    return mark.wake > now ? 'later' : 'chats'
  }
  return updated > mark.updated ? 'chats' : 'done'
}
