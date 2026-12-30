import { useEffect } from 'react'
import { addAppKeyListener, removeAppKeyListener } from '@/lib/keyboard/app-keyboard-router'
import { hasVisibleOverlay } from '@/lib/overlay-interaction/visible-overlay'
import { appStoreActions } from '@/store/actions'
import { useAppStoreKey } from '@/store/use-app-store-keys'

export function usePoolEscape(blocked: boolean) {
  const activeModal = useAppStoreKey('activeModal')
  useEffect(() => {
    if (blocked || activeModal !== 'none') {
      return
    }
    function escape(event: KeyboardEvent) {
      if (
        event.key === 'Escape' &&
        !event.defaultPrevented &&
        !event.isComposing &&
        !hasVisibleOverlay()
      ) {
        event.preventDefault()
        appStoreActions.closeAutomationsPage()
      }
    }
    addAppKeyListener('keydown', escape)
    return () => removeAppKeyListener('keydown', escape)
  }, [blocked, activeModal])
}
