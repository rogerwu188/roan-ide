import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import process from 'node:process'
import { ROAND_CLI_PACKAGE_FILENAME } from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import {
  setAppEnvironment,
  type AppEnvironment
} from '../../../shared/app-lifecycle/app-environment'
import { createNodeServiceEnvironment } from '../../backend/node-service-environment'
import { setSecretStore } from '../../../shared/secure-storage/secret-store'
import { resolveRoandInstallRoot, resolveRoandPath } from './roand-app-paths'
import { getRoandCliLauncherPath } from '../serve-startup/roand-cli-launcher'
import { createRoandSecretStore, type RoandSecretStore } from '../credentials/roand-secret-store'
import { setSpeechServiceFactories } from '../../speech/speech-runtime-service'
import { roandSpeechServiceFactories } from './roand-speech-services'
import { enableOsTrustForRoanRequests } from '../../network/node-system-ca'

let quitRegisteredHandlers = (): void => {}

export function runRoandQuitHandlers(): void {
  quitRegisteredHandlers()
}

function createNodeAppEnvironment(): AppEnvironment {
  const host = createNodeServiceEnvironment({
    getPath: resolveRoandPath,
    getAppPath: () => resolveRoandInstallRoot(),
    getVersion: () => process.env.ROAN_VERSION ?? '0.0.0-roand',
    isPackaged: () => true,
    getCliLauncherPath: getRoandCliLauncherPath
  })
  quitRegisteredHandlers = host.runQuitHandlers
  return host.environment
}

let roandSecretStore: RoandSecretStore | null = null

export async function prepareRoandSecretStore(
  keyDir: string,
  userDataPath: string
): Promise<boolean> {
  if (!roandSecretStore) {
    throw new Error('roand_secret_store_not_installed — call installRoandHostAdapters() first')
  }
  return roandSecretStore.prepare({ keyDir, userDataPath })
}

/** Stamp the bundle’s own release so inherited desktop versions cannot misidentify this server. */
export function stampRoandAppVersion(installRoot: () => string = resolveRoandInstallRoot): void {
  let version: unknown
  try {
    const path = join(installRoot(), ...ROAND_CLI_PACKAGE_FILENAME.split('/'))
    const parsed: unknown = JSON.parse(readFileSync(path, 'utf8'))
    version = parsed && typeof parsed === 'object' && 'version' in parsed ? parsed.version : null
  } catch {
    return
  }
  if (typeof version === 'string' && version.length > 0) {
    process.env.ROAN_APP_VERSION = version
  }
}

export function installRoandHostAdapters(): void {
  enableOsTrustForRoanRequests()
  stampRoandAppVersion()
  setAppEnvironment(createNodeAppEnvironment())
  roandSecretStore = createRoandSecretStore()
  setSecretStore(roandSecretStore)
  setSpeechServiceFactories(roandSpeechServiceFactories)
}
