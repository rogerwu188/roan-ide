import {
  ROAN_APP_RESTART_ABORTED_EVENT,
  ROAN_APP_RESTART_STARTED_EVENT,
  ROAN_UPDATER_QUIT_AND_INSTALL_ABORTED_EVENT,
  ROAN_UPDATER_QUIT_AND_INSTALL_STARTED_EVENT
} from '../../../../shared/updater/updater-renderer-events'
import { ROAN_RENDERER_SHUTDOWN_CHECKPOINT_ABORTED_EVENT } from '../../../../shared/app-lifecycle/shutdown/renderer-shutdown-events'

let intentionalAppRestartInProgress = false

export function isIntentionalAppRestartInProgress(): boolean {
  return intentionalAppRestartInProgress
}

export function registerUpdaterBeforeUnloadBypass(): () => void {
  const markInProgress = (): void => {
    intentionalAppRestartInProgress = true
  }
  const clearInProgress = (): void => {
    intentionalAppRestartInProgress = false
  }

  window.addEventListener(ROAN_UPDATER_QUIT_AND_INSTALL_STARTED_EVENT, markInProgress)
  window.addEventListener(ROAN_UPDATER_QUIT_AND_INSTALL_ABORTED_EVENT, clearInProgress)
  window.addEventListener(ROAN_APP_RESTART_STARTED_EVENT, markInProgress)
  window.addEventListener(ROAN_APP_RESTART_ABORTED_EVENT, clearInProgress)
  window.addEventListener(ROAN_RENDERER_SHUTDOWN_CHECKPOINT_ABORTED_EVENT, clearInProgress)

  return () => {
    window.removeEventListener(ROAN_UPDATER_QUIT_AND_INSTALL_STARTED_EVENT, markInProgress)
    window.removeEventListener(ROAN_UPDATER_QUIT_AND_INSTALL_ABORTED_EVENT, clearInProgress)
    window.removeEventListener(ROAN_APP_RESTART_STARTED_EVENT, markInProgress)
    window.removeEventListener(ROAN_APP_RESTART_ABORTED_EVENT, clearInProgress)
    window.removeEventListener(ROAN_RENDERER_SHUTDOWN_CHECKPOINT_ABORTED_EVENT, clearInProgress)
    // HMR can re-register listeners; cleanup must reset the flag so failed restarts cannot suppress later unsaved-change prompts.
    intentionalAppRestartInProgress = false
  }
}
