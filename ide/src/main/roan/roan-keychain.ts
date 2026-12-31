import { translateMain } from '../i18n/main-translate'
import {
  readAccountSettings,
  resolveRoanBaseUrl
} from './roan-settings'
import { reviewOwner } from './roan-review-comments'
import { app, safeStorage } from 'electron'
import { execFile } from 'node:child_process'
import { promises as fs } from 'node:fs'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { windowsCredential, ROAN_KEYCHAIN_ACCOUNT } from './roan-windows-credential'

const execFileAsync = promisify(execFile)

/** 钥匙串条目：macOS Keychain 的服务名 / Windows Credential Manager 的 TargetName。 */
export const ROAN_KEYCHAIN_SERVICE = 'life.roan.ide.scheduler'
export { ROAN_KEYCHAIN_ACCOUNT } from './roan-windows-credential'
const LINUX_KEY_FILE = 'roan-scheduler-key.bin'

export type RoanKeychainSource = 'keychain' | 'env' | 'none'

function testKeyFromEnv(): string | null {
  // 仅开发/测试（截图、mock 调度中心）使用；生产安装包不设置该变量。
  const raw = process.env.ROAN_TEST_KEY?.trim()
  return raw ? raw : null
}

async function darwinSave(service: string, value: string): Promise<void> {
  const command = `add-generic-password -U -a "${ROAN_KEYCHAIN_ACCOUNT}" -s "${service}" -w ${value}\n`
  if (Buffer.byteLength(command) > 4096) {
    throw new Error(
      translateMain(
        'roan.credentialsExceedTheKeychainLimit',
        'Credentials exceed the keychain limit'
      )
    )
  }
  await new Promise<void>((resolve, reject) => {
    const child = execFile('/usr/bin/security', ['-i'], { timeout: 15_000 }, (error) => {
      if (error) {
        reject(
          new Error(
            translateMain('roan.cantWriteToTheSystemKeychain', 'Can’t write to the system keychain')
          )
        )
      } else {
        resolve()
      }
    })
    child.stdin?.on('error', () =>
      reject(
        new Error(
          translateMain('roan.cantWriteToTheSystemKeychain', 'Can’t write to the system keychain')
        )
      )
    )
    child.stdin?.end(command)
  })
  if ((await darwinLoad(service)) !== value) {
    throw new Error(
      translateMain('roan.cantVerifyTheKeychainEntry', 'Can’t verify the keychain entry')
    )
  }
}

async function darwinLoad(service: string): Promise<string | null> {
  try {
    const { stdout } = await execFileAsync(
      '/usr/bin/security',
      ['find-generic-password', '-a', ROAN_KEYCHAIN_ACCOUNT, '-s', service, '-w'],
      { timeout: 15_000 }
    )
    const key = stdout.trim()
    return key.length > 0 ? key : null
  } catch {
    return null
  }
}

async function darwinDelete(service: string): Promise<void> {
  try {
    await execFileAsync(
      '/usr/bin/security',
      ['delete-generic-password', '-a', ROAN_KEYCHAIN_ACCOUNT, '-s', service],
      { timeout: 15_000 }
    )
  } catch {
    // 不存在时忽略
  }
}

function linuxKeyPath(service: string): string {
  return join(
    app.getPath('userData'),
    service === ROAN_KEYCHAIN_SERVICE ? LINUX_KEY_FILE : `${service}.bin`
  )
}

async function linuxSave(service: string, key: string): Promise<void> {
  // Linux 只用于本机开发调试：优先用 Electron safeStorage 加密后写入用户目录（0600）。
  if (!safeStorage.isEncryptionAvailable()) {
    throw new Error(
      translateMain(
        'roan.systemKeyStorageUnavailableCantSaveTheKey',
        'System key storage unavailable. Can’t save the key.'
      )
    )
  }
  const encrypted = safeStorage.encryptString(key)
  await fs.writeFile(linuxKeyPath(service), encrypted, { mode: 0o600 })
}

async function linuxLoad(service: string): Promise<string | null> {
  try {
    const encrypted = await fs.readFile(linuxKeyPath(service))
    if (!safeStorage.isEncryptionAvailable()) {
      return null
    }
    return safeStorage.decryptString(encrypted)
  } catch {
    return null
  }
}

async function linuxDelete(service: string): Promise<void> {
  try {
    await fs.unlink(linuxKeyPath(service))
  } catch {
    // 不存在时忽略
  }
}

type RoanCredential = {
  baseUrl: string
  key: string
  email?: string
  role?: string
}

type LoadedKey = {
  legacy?: boolean
  key: string | null
  source: RoanKeychainSource
  email?: string
  role?: string
}
const NO_KEY: LoadedKey = { key: null, source: 'none' }
const CREDENTIAL_PREFIX = 'roan-v1.'

function serviceName(owner?: string): string {
  if (!owner) {
    return ROAN_KEYCHAIN_SERVICE
  }
  if (!/^[a-f0-9]{64}$/.test(owner)) {
    throw new Error('Invalid account')
  }
  return `${ROAN_KEYCHAIN_SERVICE}.${owner}`
}

export async function saveRoanKey(credential: RoanCredential): Promise<void> {
  const owner = reviewOwner(credential.baseUrl, credential.email)
  if (!owner) {
    throw new Error('Missing account')
  }
  const service = serviceName(owner)
  if (!credential.key.trim()) {
    throw new Error(translateMain('roan.enterAKey', 'Enter a key'))
  }
  // 凭据和签发服务器原子保存。只将安全字符送入 macOS security 的标准输入。
  const value = CREDENTIAL_PREFIX + Buffer.from(JSON.stringify(credential)).toString('base64url')
  if (process.platform === 'darwin') {
    await darwinSave(service, value)
  } else if (process.platform === 'win32') {
    await windowsCredential(service, 'set', value)
    if ((await windowsCredential(service, 'get')) !== value) {
      throw new Error(
        translateMain(
          'roan.cantSaveToWindowsCredentialManager',
          'Can’t save to Windows Credential Manager'
        )
      )
    }
  } else {
    await linuxSave(service, value)
  }
}

export async function loadRoanKey(baseUrl?: string, requestedOwner?: string): Promise<LoadedKey> {
  const settings = readAccountSettings()
  baseUrl ??= settings.baseUrl
  const envKey = testKeyFromEnv()
  if (envKey && !requestedOwner && baseUrl === resolveRoanBaseUrl()) {
    return { key: envKey, source: 'env' }
  }

  const owner = requestedOwner ?? settings.activeOwner
  const account = settings.accounts?.find((a) => a.owner === owner && !a.signedOut)
  if (owner !== undefined && (!account || account.baseUrl !== baseUrl)) {
    return NO_KEY
  }
  if (!requestedOwner && baseUrl !== settings.baseUrl) {
    return NO_KEY
  }
  const legacy = !account || account.legacy === true
  const service = serviceName(legacy ? undefined : account.owner)
  const value =
    process.platform === 'darwin'
      ? await darwinLoad(service)
      : process.platform === 'win32'
        ? await windowsCredential(service, 'get')
        : await linuxLoad(service)
  if (!value) {
    return NO_KEY
  }
  if (!value.startsWith(CREDENTIAL_PREFIX)) {
    // Sign in again if the credential does not identify its issuer.
    return NO_KEY
  }
  try {
    const stored = JSON.parse(
      Buffer.from(value.slice(CREDENTIAL_PREFIX.length), 'base64url').toString()
    ) as RoanCredential
    if (stored.baseUrl !== baseUrl || typeof stored.key !== 'string' || !stored.key) {
      return NO_KEY
    }
    const email = stored.email ?? account?.email
    if (account && reviewOwner(baseUrl, email) !== account.owner) {
      return NO_KEY
    }
    return { key: stored.key, source: 'keychain', email, role: stored.role, legacy }
  } catch {
    return NO_KEY
  }
}

export async function deleteRoanKey(): Promise<void> {
  const { accounts, activeOwner } = readAccountSettings()
  const account = accounts?.find((a) => a.owner === activeOwner)
  if (activeOwner !== undefined && !account) {
    return
  }
  const service = serviceName(account?.legacy ? undefined : account?.owner)
  if (process.platform === 'darwin') {
    await darwinDelete(service)
  } else if (process.platform === 'win32') {
    await windowsCredential(service, 'delete')
  } else {
    await linuxDelete(service)
  }
}

export function redactKey(text: string, key: string | null): string {
  if (!key || key.length < 6) {
    return text
  }
  return text.split(key).join('[redacted]')
}
