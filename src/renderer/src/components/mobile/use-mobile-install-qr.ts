import { useEffect, useState } from 'react'
import type { InstallCopy } from './mobile-platform-copy'
import type { MobilePageStage } from './mobile-page-stage'

async function renderQrDataUrl(text: string): Promise<string> {
  const { default: QRCodeBrowser } = await import('qrcode/lib/browser')
  return QRCodeBrowser.toDataURL(text, {
    errorCorrectionLevel: 'M',
    margin: 2,
    width: 232
  })
}

/**
 * Render an install QR only for a verified install URL from the trusted release source.
 * An unavailable platform (or any stage outside the flow) clears the QR without loading the QR renderer.
 */
export function useMobileInstallQr(
  stage: MobilePageStage | null,
  installCopy: InstallCopy
): string | null {
  const installUrl = installCopy.available ? installCopy.url : null
  const [installQrUrl, setInstallQrUrl] = useState<string | null>(null)

  useEffect(() => {
    setInstallQrUrl(null)
    if (stage !== 'flow' || installUrl === null) {
      return
    }
    let cancelled = false
    void (async () => {
      try {
        const dataUrl = await renderQrDataUrl(installUrl)
        if (!cancelled) {
          setInstallQrUrl(dataUrl)
        }
      } catch {
        if (!cancelled) {
          setInstallQrUrl(null)
        }
      }
    })()
    return () => {
      cancelled = true
    }
  }, [installUrl, stage])

  return installQrUrl
}
