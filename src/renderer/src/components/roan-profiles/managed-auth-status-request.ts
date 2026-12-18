import { useEffect } from 'react'
import { appStoreActions } from '@/store/actions'
import { useAppStoreKey } from '@/store/use-app-store-keys'

export function useManagedAuthStatus() {
  const authStatus = useAppStoreKey('roanProfileAuthStatus')
  const authStatusError = useAppStoreKey('roanProfileAuthStatusError')
  const retrying = useAppStoreKey('roanProfileAuthStatusLoading')

  useEffect(() => {
    if (authStatus === null && !authStatusError) {
      void appStoreActions.fetchRoanProfileAuthStatus('initial')
    }
  }, [authStatus, authStatusError])

  return {
    authStatus,
    authStatusError,
    retrying,
    retry: () => {
      void appStoreActions.fetchRoanProfileAuthStatus('retry')
    }
  }
}
