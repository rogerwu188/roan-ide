import { canRunRoanNative } from '../../../../../../../shared/roan/execution-policy'

/** Recheck the desktop login even for a TUI that was already running. */
export async function checkNativeChatExecution(): Promise<boolean> {
  try {
    return canRunRoanNative(await window.api.roan.getAuthStatus())
  } catch {
    return false
  }
}
