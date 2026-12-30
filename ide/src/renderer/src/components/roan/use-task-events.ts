import { useEffect, useState } from 'react'
import type { RoanTaskEvent, RoanTaskStreamUpdate } from '../../../../shared/roan/types'
import { pollRoan } from './roan-poll'
import { object } from './task-progress'

export type TaskFeed = {
  events: RoanTaskEvent[]
  forbidden?: boolean
  loading?: boolean
  retry?: boolean
  older?: () => void
  latest?: () => void
}

const empty: TaskFeed = { events: [] }
const maxEvents = 1200
const maxChars = 8 * 1024 * 1024

// Keep the live tail independent from the history page being read. A reconnect
// may replay events older than the fallback snapshot; merge by durable ID.
export class TaskEventBuffer {
  private rows = new Map<string, { event: RoanTaskEvent; size: number; order: number }>()
  private size = 0
  private seq = 0
  private unordered = false
  private high = 0
  more = false

  add(event: RoanTaskEvent): boolean {
    const live = event.kind === 'live'
    const id = live ? 0 : Number(event.id)
    const key = live
      ? `live:${String(object(event.payload ?? event).message_id)}`
      : String(event.id ?? `seq:${++this.seq}`)
    const previous = this.rows.get(key)
    if (previous) {
      if (!live) {
        return false
      }
      const before = object(previous.event.payload ?? previous.event).text
      const next = object(event.payload ?? event).text
      if (typeof before === 'string' && typeof next === 'string' && before.startsWith(next)) {
        return false
      }
    }
    if (id && id < this.high) {
      this.unordered = true
    }
    if (id) {
      this.high = Math.max(this.high, id)
    }
    const size = JSON.stringify(event).length
    this.size += size - (previous?.size ?? 0)
    // Keep previews next to their original turn when a late replay fills a gap.
    const order = previous?.order ?? (id || this.high)
    this.rows.set(key, { event, size, order })
    if (this.rows.size > maxEvents || this.size > maxChars) {
      this.sort()
      while (this.rows.size && (this.rows.size > maxEvents || this.size > maxChars)) {
        const oldest = this.rows.keys().next().value!
        this.size -= this.rows.get(oldest)!.size
        this.rows.delete(oldest)
        this.more = true
      }
    }
    return true
  }

  private sort() {
    if (!this.unordered) {
      return
    }
    this.rows = new Map([...this.rows].sort(([, a], [, b]) => a.order - b.order))
    this.unordered = false
  }

  list() {
    this.sort()
    return Array.from(this.rows.values(), (row) => row.event)
  }

  prepend(events: RoanTaskEvent[], more: boolean) {
    if (
      this.rows.size + events.length > maxEvents ||
      this.size + JSON.stringify(events).length > maxChars
    ) {
      return false
    }
    for (const event of events) {
      this.add(event)
    }
    this.more = more
    return true
  }
}

export function useTaskEvents(
  id: string | undefined,
  refresh: (id: string) => Promise<void>
): TaskFeed {
  const [feed, setFeed] = useState<TaskFeed & { id?: string }>(empty)
  useEffect(() => {
    if (!id) {
      setFeed(empty)
      return
    }
    const api = window.api.roan
    const taskId = id
    const tail = new TaskEventBuffer()
    let history: RoanTaskEvent[] | undefined
    let more = false
    let loading = false
    let retry = false
    let active = true
    let flush: number | undefined
    let fallback: (() => void) | undefined
    let generation = 0

    function publish() {
      if (!active) {
        return
      }
      const events = history ?? tail.list()
      const before = Number(events.find((e) => e.id && e.kind !== 'live')?.id)
      const canLoad = api.olderTaskEvents && before && (history ? more : tail.more)
      setFeed({
        id,
        events,
        loading,
        retry,
        older: canLoad ? () => void older(before) : undefined,
        latest: history
          ? () => {
              generation++
              loading = retry = false
              history = undefined
              publish()
            }
          : undefined
      })
    }
    function deny() {
      if (!active) {
        return
      }
      active = false
      fallback?.()
      setFeed({ id, events: [], forbidden: true })
    }
    async function older(before: number) {
      if (loading || !active) {
        return
      }
      const version = ++generation
      loading = true
      retry = false
      publish()
      const result = await api.olderTaskEvents?.(taskId, before).catch(() => undefined)
      if (!active || version !== generation) {
        return
      }
      if (result?.forbidden) {
        return deny()
      }
      loading = false
      retry = !result?.ok
      if (result?.events?.length) {
        more = !!result.more
        if (history || !tail.prepend(result.events, more)) {
          history = result.events
        }
      } else if (result?.ok) {
        if (history) {
          more = false
        } else {
          tail.more = false
        }
      }
      publish()
    }
    function receive(update: RoanTaskStreamUpdate) {
      if (!active) {
        return
      }
      if (update.type === 'forbidden') {
        return deny()
      }
      if (update.type === 'end') {
        void refresh(taskId)
        return
      }
      if (update.type === 'unavailable') {
        fallback ??= pollRoan(async () => {
          const res = await api.getTaskEvents(taskId).catch(() => undefined)
          if (res?.forbidden) {
            deny()
          } else if (res?.ok) {
            receive({ type: 'snapshot', events: res.events ?? [] })
          }
        }, 3000)
        return
      }
      let changed = false
      if (update.type === 'snapshot') {
        if (update.events.length >= 200) {
          tail.more = true
        }
        for (const event of update.events) {
          changed = tail.add(event) || changed
        }
      } else if (update.type === 'event') {
        changed = tail.add(update.event)
      }
      if (changed && !history && flush === undefined) {
        flush = window.setTimeout(() => {
          flush = undefined
          if (!history) {
            publish()
          }
        }, 40)
      }
    }
    const unsubscribe = api.watchTaskEvents?.(id, receive)
    if (!unsubscribe) {
      receive({ type: 'unavailable' })
    }
    return () => {
      active = false
      window.clearTimeout(flush)
      unsubscribe?.()
      fallback?.()
    }
  }, [id, refresh])
  return feed.id === id ? feed : empty
}
