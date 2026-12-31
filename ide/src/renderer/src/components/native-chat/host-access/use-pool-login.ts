import { useCallback, useEffect, useRef, useSyncExternalStore, type RefObject } from 'react'
import { getRoanAuthState, useRoanAuth } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi, subscribeRoanUi } from '@/components/roan/roan-ui-state'
import { canRunRoanNative, canUsePoolExecutor } from '../../../../../shared/roan/execution-policy'
import type { NativeChatComposerHandle } from '../composer/native-chat-composer-types'

const loginOpen = () => getRoanUiState().loginOpen

export function usePoolLogin(
  sessionId: string,
  enabled: boolean,
  composer: RefObject<NativeChatComposerHandle | null>
) {
  const pending = useRef<{ sessionId: string; owner?: string } | null>(null)
  const { status, pool, loading } = useRoanAuth()
  const signingIn = useSyncExternalStore(subscribeRoanUi, loginOpen, loginOpen)

  // Resubmit after React has installed the correct transport, never from a login event callback.
  useEffect(() => {
    const request = pending.current
    if (!request) {
      return
    }
    if (!enabled || request.sessionId !== sessionId || canRunRoanNative(status)) {
      pending.current = null
      return
    }
    if (signingIn || loading) {
      return
    }
    if (!canUsePoolExecutor(status) || (request.owner && request.owner !== status?.reviewOwner)) {
      pending.current = null
      return
    }
    if (pool) {
      pending.current = null
      composer.current?.submit?.()
    }
  }, [composer, enabled, loading, pool, sessionId, signingIn, status])

  return useCallback(() => {
    const auth = getRoanAuthState()
    if (!enabled || !window.api?.roan || canRunRoanNative(auth.status)) {
      return true
    }
    const connected = canUsePoolExecutor(auth.status)
    if (connected && auth.pool && auth.pool === pool) {
      pending.current = null
      return true
    }
    pending.current = { sessionId, owner: auth.status?.reviewOwner }
    if (!connected) {
      roanUi.openLogin()
    }
    return false
  }, [enabled, pool, sessionId])
}
