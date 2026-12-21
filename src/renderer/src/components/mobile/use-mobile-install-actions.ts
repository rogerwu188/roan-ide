import { useCallback } from 'react'
import { toast } from 'sonner'
import { useMountedRef } from '@/hooks/useMountedRef'
import { translate } from '@/i18n/i18n'
import type { InstallCopy } from './mobile-platform-copy'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'

/** Install actions only ever act on a verified install URL; an unavailable platform does nothing. */
export function useMobileInstallActions(installCopy: InstallCopy): {
  copyInstallUrl: () => Promise<void>
  openInstallUrl: () => void
} {
  const mountedRef = useMountedRef()
  const installUrl = installCopy.available ? installCopy.url : null

  const openInstallUrl = useCallback((): void => {
    if (installUrl === null) {
      return
    }
    openAppHttpLink(installUrl)
  }, [installUrl])

  const copyInstallUrl = useCallback(async (): Promise<void> => {
    if (installUrl === null) {
      return
    }
    try {
      await window.api.ui.writeClipboardText(installUrl)
      if (mountedRef.current) {
        toast.success(
          translate('auto.components.mobile.MobilePage.fad833de8d', 'Install link copied')
        )
      }
    } catch (error) {
      console.error('writeClipboardText failed', error)
      if (mountedRef.current) {
        toast.error(
          translate('auto.components.mobile.MobilePage.baea63c445', 'Failed to copy link')
        )
      }
    }
  }, [installUrl, mountedRef])

  return { copyInstallUrl, openInstallUrl }
}
