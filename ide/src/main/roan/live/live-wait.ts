import { randomUUID } from 'node:crypto'
import type { LiveWait } from '../../../shared/roan/auth-types'
import type { LiveModels } from './live-protocol'

type Session = { wait: LiveWait | null; send: (command: string) => void }
const sessions = new Map<string, Session>()
let notify: ((sessionId: string) => void) | undefined

export function onLiveWaitChanged(listener: (sessionId: string) => void) {
  notify = listener
}

export function currentLiveWait(sessionId: string) {
  return sessions.get(sessionId)?.wait ?? null
}

export function stopLiveWait(sessionId: string, id: string) {
  const session = sessions.get(sessionId)
  if (session?.wait && session.wait.id === id) {
    session.send(id)
  }
}

export function updateLiveCatalog(sessionId: string, catalog: LiveModels) {
  sessions.get(sessionId)?.send(`catalog:${JSON.stringify(catalog)}`)
}

/** Only the desktop pipe knows this prefix. A remote diagnostic cannot impersonate a ctl frame. */
export function trackLiveWait(sessionId: string, write: (line: string) => void) {
  const prefix = `roan-wait-${randomUUID()}:`
  const session: Session = { wait: null, send: (command) => write(`${prefix}${command}\n`) }
  if (sessionId) {
    const replacing = currentLiveWait(sessionId)
    sessions.set(sessionId, session)
    if (replacing) {
      notify?.(sessionId)
    }
  }
  return {
    prefix,
    capture(line: string, cut: boolean) {
      if (!line.startsWith(prefix)) {
        return false
      }
      if (!cut && sessions.get(sessionId) === session) {
        const body = line.slice(prefix.length)
        const split = body.indexOf(':')
        const id = body.slice(0, split)
        const reason = body.slice(split + 1).trim()
        const next = split > 0 ? { id, reason } : null
        if (session.wait?.id !== next?.id || session.wait?.reason !== next?.reason) {
          session.wait = next
          notify?.(sessionId)
        }
      }
      return true
    },
    dispose() {
      if (sessions.get(sessionId) === session) {
        sessions.delete(sessionId)
        if (session.wait) {
          notify?.(sessionId)
        }
      }
    }
  }
}
