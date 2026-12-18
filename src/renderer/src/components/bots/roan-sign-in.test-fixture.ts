// This window's ROAN IDE account, signed in or out, for tests and screenshots of what waits on sign-in.
import { useAppStore } from '@/store'
import type { AppState } from '@/store/types'
import type { RoanProfileAuthStatus } from '../../../../shared/roan-profiles/roan-profiles'
import type { NativeChatBotKickoffView } from '../native-chat/native-chat-bot-kickoff-view'

export const ROAN_CONNECTED: RoanProfileAuthStatus = {
  activeProfileId: 'p1',
  configured: true,
  state: 'connected',
  persistence: 'encrypted'
}
export const ROAN_SIGNED_OUT: RoanProfileAuthStatus = { ...ROAN_CONNECTED, state: 'local' }

/** Sign in as the browser would finish it: `before` runs, then the window is signed in. */
export function roanSignIn(before?: () => unknown): AppState['connectCurrentRoanProfile'] {
  return async () => {
    await before?.()
    useAppStore.setState({ roanProfileAuthStatus: ROAN_CONNECTED })
    return { status: 'connected', auth: ROAN_CONNECTED, activeProfileId: 'p1', profiles: [] }
  }
}

/** A bot chat that takes every send. */
export function chatTakingSends(
  send: (text: string) => Promise<boolean>
): NativeChatBotKickoffView {
  return {
    live: false,
    send,
    sendBlockedReason: () => undefined,
    bot: null,
    sessionId: 'chat-1',
    firstScreen: null,
    firstKickoffId: null
  }
}
