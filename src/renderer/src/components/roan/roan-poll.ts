/** Wait for the current request to settle. Resume immediately when the workbench is visible. */
export function pollRoan(refresh: () => Promise<void>, delay: number): () => void {
  let stopped = false
  let pending = false
  let timer: number | undefined
  async function tick(): Promise<void> {
    if (pending || stopped) {
      return
    }
    pending = true
    try {
      await refresh()
    } finally {
      pending = false
      if (!stopped && !document.hidden) {
        timer = window.setTimeout(() => void tick(), delay)
      }
    }
  }
  function handleVisibility(): void {
    window.clearTimeout(timer)
    if (!document.hidden) {
      void tick()
    }
  }
  document.addEventListener('visibilitychange', handleVisibility)
  void tick()
  return () => {
    stopped = true
    document.removeEventListener('visibilitychange', handleVisibility)
    window.clearTimeout(timer)
  }
}
