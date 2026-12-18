// Proof-rig entry only, never built into a release: the server entry plus the updater wiring that
// production startup does not have yet. P12 moves this registration into the real entry.
import process from 'node:process'
import { ROAND_MANAGED_ACTIVATION_ROOT_ENV } from '../../../../shared/remote-runtime/serve-supervisor/roand-managed-launch-env'
import { ROAN_SERVE_APPIMAGE_ENV } from '../../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'
import { resolveUserDataPath } from '../../host-runtime/roand-app-paths'
import { setRoandBeforeStartHook } from '../../serve-startup/roand-command-startup'
import { configureRoandRemoteUpdaterForLaunch } from '../roand-remote-updater-eligibility'

setRoandBeforeStartHook((launch) =>
  configureRoandRemoteUpdaterForLaunch(
    {
      platform: process.platform,
      arch: process.arch,
      supervisorOwned: launch.supervisorOwned,
      managed: Boolean(process.env[ROAND_MANAGED_ACTIVATION_ROOT_ENV]),
      appImage: Boolean(process.env[ROAN_SERVE_APPIMAGE_ENV])
    },
    {
      userDataPath: resolveUserDataPath(),
      installRoot: launch.installRoot,
      getShutdownTrigger: launch.getShutdownTrigger
    }
  )
)
// After the registration: the entry starts the server as it loads.
void import('../../main')
