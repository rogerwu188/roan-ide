import { toast } from 'sonner'
import { useAppStore } from '../../store'
import { SIGN_IN_FAILED_TOAST_ID } from '../../store/slices/roan-profiles/roan-profiles-auth-actions'
import { subscribeAppStoreKeys } from '../../store/use-app-store-keys'

export function registerRoanProfileAuthIpcBridge(unsubs: (() => void)[]): void {
  const api = window.api.roanProfiles
  let wasConnected = useAppStore.getState().roanProfileAuthStatus?.state === 'connected'
  unsubs.push(
    subscribeAppStoreKeys(['roanProfileAuthStatus'], () => {
      const connected = useAppStore.getState().roanProfileAuthStatus?.state === 'connected'
      // Why: the failed sign-in toast has no timeout, so any route that signs in must clear it.
      if (connected && !wasConnected) {
        toast.dismiss(SIGN_IN_FAILED_TOAST_ID)
      }
      wasConnected = connected
    })
  )
  if (typeof api?.onAuthStatusChanged === 'function') {
    unsubs.push(
      api.onAuthStatusChanged(() => {
        void useAppStore.getState().fetchRoanProfileAuthStatus()
      })
    )
  }
  if (typeof api?.onSignInProgressChanged === 'function') {
    // Why: a sign-in can already be in flight when this window loads; a later event or teardown wins.
    let ignoreSnapshot = false
    const unsubscribe = api.onSignInProgressChanged((progress) => {
      ignoreSnapshot = true
      useAppStore.setState({ roanProfileSignInProgress: progress })
    })
    unsubs.push(() => {
      ignoreSnapshot = true
      unsubscribe()
    })
    void Promise.resolve()
      .then(() => api.signInProgress())
      .then((progress) => {
        if (!ignoreSnapshot) {
          useAppStore.setState({ roanProfileSignInProgress: progress ?? null })
        }
      })
      .catch(() => {})
  }
}
