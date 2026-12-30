import { useEffect } from 'react'
import { useLatestHandler } from '@/lib/use-latest-handler'

/** Runs `open` for each new non-zero request. */
export function useOpenRequest(request: number | undefined, open: () => void): void {
  const openLatest = useLatestHandler(open)
  useEffect(() => {
    if (!request) {
      return
    }
    // A dialog focuses its first field as it mounts, which would close a list opened sooner.
    const frame = requestAnimationFrame(() => openLatest())
    return () => cancelAnimationFrame(frame)
  }, [openLatest, request])
}
