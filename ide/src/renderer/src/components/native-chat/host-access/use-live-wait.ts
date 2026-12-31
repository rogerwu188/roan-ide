import { useEffect, useState } from 'react'
import type { LiveWait } from '../../../../../shared/roan/auth-types'
import type { nativeChatStructuredStopControls } from '../session/structured/writes/native-chat-structured-stop-controls'

type Controls = ReturnType<typeof nativeChatStructuredStopControls>['composer']

export function useLiveWait(sessionId: string | null, controls: Controls) {
  const [current, setCurrent] = useState<{ sessionId: string; wait: LiveWait } | null>(null)
  useEffect(() => {
    if (!sessionId) {
      return
    }
    return window.api?.roan?.watchLiveWait?.(sessionId, (wait) =>
      setCurrent(wait ? { sessionId, wait } : null)
    )
  }, [sessionId])
  const wait = current?.sessionId === sessionId ? current.wait : null
  if (!wait || !sessionId) {
    return { controls }
  }
  return {
    activity: wait.reason ? { kind: 'description' as const, text: wait.reason } : undefined,
    controls: {
      ...controls,
      isWorking: true,
      onStop() {
        if (controls.isStopping) {
          return
        }
        controls.onStop?.()
        void window.api.roan.stopLiveWait(sessionId, wait.id).catch(() => {})
      }
    }
  }
}
