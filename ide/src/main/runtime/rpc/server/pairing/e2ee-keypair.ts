import { readNodeFileSyncWithinLimit } from '../../../../../shared/file-content/node-bounded-file-reader'
// QR public keys let paired clients derive application-layer ECDH encryption over plain WebSockets.
import { lstatSync } from 'node:fs'
import { join } from 'node:path'
import nacl from 'tweetnacl'
import {
  hardenExistingSecureFile,
  writeSecureJsonFile
} from '../../../../../shared/secure-storage/secure-file'
import {
  E2EE_KEYPAIR_FILENAME as KEYPAIR_FILENAME,
  MAX_E2EE_KEYPAIR_FILE_BYTES as MAX_KEYPAIR_FILE_BYTES
} from '../../../../../shared/remote-runtime/host-store/runtime-e2ee-keypair-file'

const KEYPAIR_VERSION = 1

type KeypairFile = {
  v: number
  publicKeyB64: string
  secretKeyB64: string
}

export type E2EEKeypair = {
  publicKey: Uint8Array
  secretKey: Uint8Array
  publicKeyB64: string
}

// Advertise the key derived from the listener's secret, not a mismatched stored public key; leave the file intact.
function keypairFromSecret(secretKey: Uint8Array, storedPublicKey: Uint8Array): E2EEKeypair {
  const { publicKey } = nacl.box.keyPair.fromSecretKey(secretKey)
  if (!Buffer.from(publicKey).equals(Buffer.from(storedPublicKey))) {
    console.warn(
      '[e2ee] stored public key does not match the secret key; advertising the derived key'
    )
  }
  return { publicKey, secretKey, publicKeyB64: Buffer.from(publicKey).toString('base64') }
}

export function loadOrCreateE2EEKeypair(userDataPath: string): E2EEKeypair {
  const filePath = join(userDataPath, KEYPAIR_FILENAME)

  try {
    if (lstatSync(filePath, { throwIfNoEntry: false })) {
      hardenExistingSecureFile(filePath)
      const raw: KeypairFile = JSON.parse(
        readNodeFileSyncWithinLimit(filePath, MAX_KEYPAIR_FILE_BYTES, {
          regularFileOnly: true
        }).buffer.toString('utf8')
      )
      if (
        raw.v === KEYPAIR_VERSION &&
        typeof raw.publicKeyB64 === 'string' &&
        typeof raw.secretKeyB64 === 'string'
      ) {
        const publicKey = Buffer.from(raw.publicKeyB64, 'base64')
        const secretKey = Buffer.from(raw.secretKeyB64, 'base64')
        if (publicKey.length === 32 && secretKey.length === 32) {
          return keypairFromSecret(secretKey, publicKey)
        }
      }
      throw new Error('Invalid or unsupported pairing identity')
    }
  } catch (error) {
    throw new Error(
      `Cannot read the E2EE keypair at ${filePath}. Refusing to regenerate it, which would invalidate every paired device.`,
      { cause: error }
    )
  }

  return writeNewE2EEKeypair(userDataPath)
}

/** Atomically replaces any stored keypair with a fresh one. */
export function writeNewE2EEKeypair(
  userDataPath: string,
  write: (path: string, value: unknown) => boolean = (path, value) =>
    writeSecureJsonFile(path, value, { durable: 'compatible' })
): E2EEKeypair {
  const keypair = nacl.box.keyPair()
  const publicKeyB64 = Buffer.from(keypair.publicKey).toString('base64')
  const secretKeyB64 = Buffer.from(keypair.secretKey).toString('base64')

  const data: KeypairFile = { v: KEYPAIR_VERSION, publicKeyB64, secretKeyB64 }
  write(join(userDataPath, KEYPAIR_FILENAME), data)

  return { publicKey: keypair.publicKey, secretKey: keypair.secretKey, publicKeyB64 }
}
