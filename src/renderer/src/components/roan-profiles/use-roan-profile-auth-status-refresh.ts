import { useEffect } from 'react'
import { appStoreActions } from '@/store/actions'

/** Refresh cached auth on surface mount so post-launch revocation appears; retain the cached display while fetching. */
export function useRoanProfileAuthStatusRefresh(): void {
  const fetchAuthStatus = appStoreActions.fetchRoanProfileAuthStatus
  useEffect(() => {
    void fetchAuthStatus()
  }, [fetchAuthStatus])
}
