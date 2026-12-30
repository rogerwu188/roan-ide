import { ipcMain, type WebContents } from 'electron'
import type { RoanTaskStreamUpdate } from '../../shared/roan/types'
import { roanBaseUrl } from './roan-http'
import { loadRoanKey } from './roan-keychain'
import { olderEvents, watchEvents } from './roan-task-stream'

type Subscription = {
  taskId: string
  token: number
  stop: () => void
  history: (before: number) => ReturnType<typeof olderEvents>
}

const subscriptions = new Map<WebContents, Subscription>()

export function closeTaskStreams(): void {
  for (const subscription of subscriptions.values()) subscription.stop()
}

export function registerTaskStreams(): void {
  ipcMain.handle('roan:watchTaskEvents', ({ sender }, taskId: string, token: number) => {
    subscriptions.get(sender)?.stop()
    if (typeof taskId !== 'string' || !/^[\w-]+$/.test(taskId) || !Number.isSafeInteger(token))
      return
    const controller = new AbortController()
    const { signal } = controller
    const base = roanBaseUrl()
    const url = new URL('/v1/tasks/' + encodeURIComponent(taskId) + '/events', base).href
    const stop = () => {
      controller.abort()
      sender.removeListener('destroyed', stop)
      sender.removeListener('did-start-navigation', navigate)
      subscriptions.delete(sender)
    }
    function navigate(details: Electron.WebContentsDidStartNavigationEventParams) {
      if (details.isMainFrame && !details.isSameDocument) stop()
    }
    sender.once('destroyed', stop)
    sender.on('did-start-navigation', navigate)
    const send = (update: RoanTaskStreamUpdate) => {
      if (signal.aborted || sender.isDestroyed()) return
      sender.send('roan:taskEvent', token, update)
      if (update.type === 'forbidden') stop()
    }
    const request = async (suffix: string, abort: AbortSignal, after?: number) => {
      const { key } = await loadRoanKey(base)
      abort.throwIfAborted()
      if (base !== roanBaseUrl()) {
        stop()
        throw new Error('ROAN account changed')
      }
      return fetch(url + suffix, {
        redirect: 'error',
        signal: abort,
        headers: {
          Accept: suffix ? 'application/json' : 'text/event-stream',
          ...(key ? { Authorization: 'Bearer ' + key } : {}),
          ...(after ? { 'Last-Event-ID': String(after) } : {})
        }
      })
    }
    let pending = false
    subscriptions.set(sender, {
      token,
      taskId,
      stop,
      async history(before) {
        if (pending) return { ok: false }
        pending = true
        try {
          const result = await olderEvents(request, before, signal)
          if (signal.aborted) return { ok: false }
          if (result.forbidden) send({ type: 'forbidden' })
          return result
        } finally {
          pending = false
        }
      }
    })
    void watchEvents(request, signal, send).catch(() => send({ type: 'unavailable' }))
  })
  ipcMain.handle('roan:unwatchTaskEvents', ({ sender }, token: number) => {
    const current = subscriptions.get(sender)
    if (current?.token === token) current.stop()
  })
  ipcMain.handle('roan:olderTaskEvents', ({ sender }, taskId: string, before: number) => {
    const current = subscriptions.get(sender)
    if (!current || current.taskId !== taskId || !Number.isSafeInteger(before) || before <= 0) {
      return { ok: false }
    }
    return current.history(before)
  })
}
