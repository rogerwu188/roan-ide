import { startRoand } from '../host-runtime/roand-entry'
import process from 'node:process'
import { ROAND_MANAGED_ACTIVATION_ROOT_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-managed-launch-env'
import { ROAN_SERVE_APPIMAGE_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'
import { ROAN_SERVE_SUPERVISED_ENV } from '../../../shared/remote-runtime/serve-supervisor/serve-supervised-terminal-durability'
import { resolveRoandInstallRoot, resolveUserDataPath } from '../host-runtime/roand-app-paths'
import { configureRoandRemoteUpdaterForLaunch } from '../updates/roand-remote-updater-eligibility'
import { ROAND_USAGE, parseArgs } from './roand-command-arguments'
import {
  installRoandShutdownSignals,
  type RoandShutdownTrigger
} from '../host-lifecycle/roand-lifecycle'
import { installRoandProcessErrorGuards } from '../host-lifecycle/roand-process-error-guards'
import { installRoandStopRequestListeners } from '../host-lifecycle/managed-stop/roand-stop-request-listener'
import { prepareRoandManagedStop } from '../host-lifecycle/managed-stop/roand-managed-stop-admission'
import { ROAND_MANAGED_STOP_PREPARE_DEADLINE_MS } from '../host-lifecycle/managed-stop/roand-stop-deadlines'
import { stopRoandAfterStartup } from '../host-lifecycle/roand-stop-after-startup'
import { takeRoandSupervisorChannel } from '../host-lifecycle/roand-supervisor-channel'
import { bindRoandIdleShutdown } from '../host-lifecycle/idle-exit/roand-managed-idle-exit-host'

export type RoandLaunch = {
  /** A supervisor that performs cutovers holds this server's IPC channel. */
  supervisorOwned: boolean
  installRoot: string
  getShutdownTrigger: () => RoandShutdownTrigger | null
}

const defaultBeforeStart = (launch: RoandLaunch): Promise<unknown> =>
  configureRoandRemoteUpdaterForLaunch(
    {
      platform: process.platform,
      arch: process.arch,
      supervisorOwned: launch.supervisorOwned,
      supervised: process.env[ROAN_SERVE_SUPERVISED_ENV] === '1',
      managed: Boolean(process.env[ROAND_MANAGED_ACTIVATION_ROOT_ENV]),
      appImage: Boolean(process.env[ROAN_SERVE_APPIMAGE_ENV])
    },
    {
      userDataPath: resolveUserDataPath(),
      installRoot: launch.installRoot,
      getShutdownTrigger: launch.getShutdownTrigger
    }
  )

let beforeStart: ((launch: RoandLaunch) => Promise<unknown>) | null = defaultBeforeStart

/** Runs once before the runtime starts, so RPC never serves without it. */
export function setRoandBeforeStartHook(hook: typeof beforeStart): void {
  beforeStart = hook
}

export async function main(argv: string[] = process.argv.slice(2)): Promise<void> {
  const options = parseArgs(argv)
  if (options.help) {
    console.log(ROAND_USAGE)
    return
  }
  // A supervised child must be stoppable by its supervisor before it can take the profile.
  const supervisor = takeRoandSupervisorChannel()
  if (supervisor.owned && !process.connected) {
    console.error('roand: the supervisor is already gone; not starting')
    process.exit(1)
  }
  await supervisor.armed().catch((error: unknown) => {
    console.error(`roand: ${error instanceof Error ? error.message : String(error)}`)
    process.exit(1)
  })
  const installRoot = resolveRoandInstallRoot()
  let shutdownTrigger: RoandShutdownTrigger | null = null
  await beforeStart?.({
    supervisorOwned: supervisor.owned,
    installRoot,
    getShutdownTrigger: () => shutdownTrigger
  }).catch((error: unknown) => {
    console.warn('[roand] A launch hook failed; starting without it', error)
  })
  // Fire-and-forget startup work can reject before its first await completes.
  installRoandProcessErrorGuards(() => shutdownTrigger)
  const startup = startRoand(options)
  const requestShutdown = installRoandShutdownSignals(() => stopRoandAfterStartup(startup))
  shutdownTrigger = requestShutdown
  const handle = await startup
  // Stop requests must name the runtime/instance established by startup.
  installRoandStopRequestListeners(
    (managedStop) =>
      requestShutdown(
        'stop request',
        undefined,
        0,
        managedStop
          ? {
              run: (signal) =>
                prepareRoandManagedStop(managedStop, undefined, undefined, undefined, signal),
              deadlineMs: ROAND_MANAGED_STOP_PREPARE_DEADLINE_MS
            }
          : undefined
      ),
    {
      installRoot,
      managedStop: handle.managedStop
    }
  )
  bindRoandIdleShutdown(requestShutdown)
}
