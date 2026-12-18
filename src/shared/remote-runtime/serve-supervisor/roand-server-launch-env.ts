import { ROAND_IDLE_TIMEOUT_ENV } from '../roand-lifecycle/roand-idle-exit-env'
import { ROAND_MANAGED_ACTIVATION_ROOT_ENV } from './roand-managed-launch-env'

/** WSL-host launch marker; SSH guests and WSLg retain their original PATH. */
export const ROAND_WSL_HOST_ENV = 'ROAN_WSL_ROAND_HOST'

/** Desktop-provided registry ID; guests cannot read it themselves. */
export const ROAND_WSL_DISTRO_GUID_ENV = 'ROAN_WSL_DISTRO_GUID'

/** The AppImage file `roan serve` runs from: roand's slot has no Electron, so its browser helper launches this. */
export const ROAN_SERVE_APPIMAGE_ENV = 'ROAN_SERVE_APPIMAGE'

/**
 * What a client puts in a server's launch env. A user's own `roand` started from one of the
 * server's shells is not that server, so every pane scrubs these.
 */
export const ROAND_SERVER_LAUNCH_ENV_KEYS = [
  // Not client-managed.
  ROAND_MANAGED_ACTIVATION_ROOT_ENV,
  // Keeps the default idle window.
  ROAND_IDLE_TIMEOUT_ENV,
  // Not a WSL host: no migration capabilities, no /mnt/c refusal, no account-push wait.
  ROAND_WSL_HOST_ENV,
  ROAND_WSL_DISTRO_GUID_ENV,
  // A user's own roand must look up its own installed app.
  ROAN_SERVE_APPIMAGE_ENV
] as const
