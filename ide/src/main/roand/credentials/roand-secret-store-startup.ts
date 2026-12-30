import { join } from 'node:path'
import { prepareRoandSecretStore } from '../host-runtime/roand-host-adapters'

export async function prepareRoandSecretStoreAndMigrate(userDataPath: string): Promise<void> {
  const { getSecretStore } = await import('../../../shared/secure-storage/secret-store')
  const { reportSecretProtectionGap } = await import('../../host/secret-protection-report')
  const { migratePlaintextCredentials, roandCredentialRoot } =
    await import('./roand-plaintext-credential-migration')
  // Keep sealing keys outside disposable ROAN_USER_DATA roots.
  if (await prepareRoandSecretStore(roandCredentialRoot(), userDataPath)) {
    await migratePlaintextCredentials(getSecretStore())
  }
  reportSecretProtectionGap({ dataFile: join(userDataPath, 'roan-data.json') })
}
