import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { requestAgentAccess } from '@/components/roan/roan-agent-access'
import { refreshRoanAuth } from '@/components/roan/roan-auth-state'

/** Recheck the desktop login even for a TUI that was already running. */
export async function checkNativeChatExecution(): Promise<boolean> {
  if (isWebClientLocation() || !window.api?.roan) {
    return true
  }
  await refreshRoanAuth()
  return requestAgentAccess()
}
