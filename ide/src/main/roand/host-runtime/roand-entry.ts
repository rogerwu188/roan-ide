import process from 'node:process'
import { enableOsTrustForRoanRequests } from '../../network/node-system-ca'
import { startBackendCore } from '../../backend/core-runtime'
import { resolveUserDataPath } from './roand-app-paths'
import { prepareRoandCliLauncher } from '../serve-startup/roand-cli-launcher'
import { installRoandHostAdapters, runRoandQuitHandlers } from './roand-host-adapters'
import { prepareRoandSecretStoreAndMigrate } from '../credentials/roand-secret-store-startup'
import type { RoandHandle, RoandOptions } from '../serve-startup/roand-start-contract'
import { stampRuntimeSourceEnv } from '../../../shared/remote-runtime/host-catalog/runtime-source-env'
import { ROAN_SERVE_SUPERVISED_ENV } from '../../../shared/remote-runtime/serve-supervisor/serve-supervised-terminal-durability'
import { trackManagedProviderRelayOwnership } from '../../provider-relay/provider-relay-ownership'

/** Resolve after transport readiness publishes the desktop-compatible serve payload. */
export async function startRoand(options: RoandOptions = {}): Promise<RoandHandle> {
  await enableOsTrustForRoanRequests()
  installRoandHostAdapters()
  trackManagedProviderRelayOwnership()
  // Worker-row writers read the boot id synchronously; prime it before any worker starts.
  void import('../../system/system-boot').then(({ readSystemBootId }) => readSystemBootId())
  // Inherited terminal identity must not fence roand’s CLI children to the launching desktop.
  stampRuntimeSourceEnv(process.env, null)
  const userDataPath = resolveUserDataPath()
  // Override inherited data roots so CLI-shared Codex homes resolve on this host.
  process.env.ROAN_USER_DATA_PATH = userDataPath
  return startBackendCore({
    userDataPath,
    supervised: process.env[ROAN_SERVE_SUPERVISED_ENV] === '1',
    options,
    prepareCliLauncher: prepareRoandCliLauncher,
    prepareSecrets: prepareRoandSecretStoreAndMigrate,
    runQuitHandlers: runRoandQuitHandlers
  })
}
