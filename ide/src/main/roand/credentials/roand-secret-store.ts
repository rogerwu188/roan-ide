// Always report available to prevent plaintext fallback; throw on seal/unseal when the key is unavailable.
import type { SecretStore } from '../../../shared/secure-storage/secret-store'
import { sweepStaleRecordStaging } from './roand-secret-key-record'
import {
  roandSecretStatePath,
  resolveState,
  type RoandSecretStorePrepareOptions,
  type StoreState
} from './roand-secret-key-resolution'
import { openRoandSecret, sealRoandSecret } from './roand-secret-sealing'
import { describeRoandHostKeyGap } from './roand-secret-protection-gap'

export type RoandSecretStore = SecretStore & {
  prepare(options: RoandSecretStorePrepareOptions): Promise<boolean>
}

export function createRoandSecretStore(
  log: (message: string) => void = (message) => console.warn(message)
): RoandSecretStore {
  let state: StoreState = { kind: 'pending' }
  const readyKey = (): Buffer => {
    if (state.kind === 'ready') {
      return state.key
    }
    throw new Error(
      state.kind === 'unavailable'
        ? state.message
        : 'roand_secret_store_not_prepared — the headless secret store has not loaded its key yet'
    )
  }
  return {
    isEncryptionAvailable: () => state.kind !== 'plaintext',
    encryptString: (plainText) => sealRoandSecret(readyKey(), plainText),
    decryptString: (cipher) => openRoandSecret(readyKey(), cipher),
    describeProtectionGap: () => {
      switch (state.kind) {
        case 'ready':
          return state.gap
        case 'unavailable':
          return state.message
        case 'plaintext':
          return state.reason
        case 'pending':
          return "ROAN IDE's headless server has not loaded its credential key yet."
      }
    },
    describeSealing: () => {
      switch (state.kind) {
        case 'ready':
          return { kind: 'host-key', warning: state.gap ?? describeRoandHostKeyGap(false) }
        case 'unavailable':
          return { kind: 'none', reason: state.message }
        case 'plaintext':
          return { kind: 'none', reason: state.reason }
        case 'pending':
          return {
            kind: 'none',
            reason: "ROAN IDE's headless server has not loaded its credential key yet."
          }
      }
    },
    async prepare(next) {
      sweepStaleRecordStaging(roandSecretStatePath(next))
      state = await resolveState(next, log)
      return state.kind === 'ready'
    }
  }
}
