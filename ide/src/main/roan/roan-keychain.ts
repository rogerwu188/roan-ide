import { translateMain } from '../i18n/main-translate'
import { readRoanBaseUrl, resolveRoanBaseUrl } from './roan-settings'
import { app, safeStorage } from 'electron'
import { execFile } from 'node:child_process'
import { promises as fs } from 'node:fs'
import { join } from 'node:path'
import { promisify } from 'node:util'

const execFileAsync = promisify(execFile)

/** 钥匙串条目：macOS Keychain 的服务名 / Windows Credential Manager 的 TargetName。 */
export const ROAN_KEYCHAIN_SERVICE = 'life.roan.ide.scheduler'
export const ROAN_KEYCHAIN_ACCOUNT = 'roan-personal-key'
const LINUX_KEY_FILE = 'roan-scheduler-key.bin'

export type RoanKeychainSource = 'keychain' | 'env' | 'none'

function testKeyFromEnv(): string | null {
  // 仅开发/测试（截图、mock 调度中心）使用；生产安装包不设置该变量。
  const raw = process.env.ROAN_TEST_KEY?.trim()
  return raw ? raw : null
}

async function darwinSave(value: string): Promise<void> {
  const command = `add-generic-password -U -a "${ROAN_KEYCHAIN_ACCOUNT}" -s "${ROAN_KEYCHAIN_SERVICE}" -w ${value}\n`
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
  if ((await darwinLoad()) !== value) {
    throw new Error(
      translateMain('roan.cantVerifyTheKeychainEntry', 'Can’t verify the keychain entry')
    )
  }
}

async function darwinLoad(): Promise<string | null> {
  try {
    const { stdout } = await execFileAsync(
      '/usr/bin/security',
      ['find-generic-password', '-a', ROAN_KEYCHAIN_ACCOUNT, '-s', ROAN_KEYCHAIN_SERVICE, '-w'],
      { timeout: 15_000 }
    )
    const key = stdout.trim()
    return key.length > 0 ? key : null
  } catch {
    return null
  }
}

async function darwinDelete(): Promise<void> {
  try {
    await execFileAsync(
      '/usr/bin/security',
      ['delete-generic-password', '-a', ROAN_KEYCHAIN_ACCOUNT, '-s', ROAN_KEYCHAIN_SERVICE],
      { timeout: 15_000 }
    )
  } catch {
    // 不存在时忽略
  }
}

/**
 * Windows Credential Manager（DPAPI 保护的通用凭据）。
 * 用 PowerShell 调 advapi32 CredWriteW / CredReadW / CredDeleteW；密钥只经子进程环境变量传递，不进命令行。
 */
const WINDOWS_CRED_SCRIPT = `
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class RoanCred {
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  public struct CREDENTIAL {
    public int Flags;
    public int Type;
    public string TargetName;
    public string Comment;
    public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
    public int CredentialBlobSize;
    public IntPtr CredentialBlob;
    public int Persist;
    public int AttributeCount;
    public IntPtr Attributes;
    public string TargetAlias;
    public string UserName;
  }
  [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
  public static extern bool CredWriteW(ref CREDENTIAL c, int flags);
  [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
  public static extern bool CredReadW(string target, int type, int flags, out IntPtr cred);
  [DllImport("advapi32.dll", SetLastError = true)]
  public static extern void CredFree(IntPtr cred);
  [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
  public static extern bool CredDeleteW(string target, int type, int flags);
  public static bool Write(string target, string user, string secret) {
    byte[] bytes = System.Text.Encoding.Unicode.GetBytes(secret);
    IntPtr blob = Marshal.AllocHGlobal(bytes.Length);
    try {
      Marshal.Copy(bytes, 0, blob, bytes.Length);
      CREDENTIAL c = new CREDENTIAL();
      c.Type = 1;
      c.TargetName = target;
      c.UserName = user;
      c.CredentialBlobSize = bytes.Length;
      c.CredentialBlob = blob;
      c.Persist = 2;
      return CredWriteW(ref c, 0);
    } finally {
      Marshal.FreeHGlobal(blob);
    }
  }
  public static string Read(string target) {
    IntPtr ptr;
    if (!CredReadW(target, 1, 0, out ptr)) { return null; }
    try {
      CREDENTIAL c = (CREDENTIAL)Marshal.PtrToStructure(ptr, typeof(CREDENTIAL));
      byte[] bytes = new byte[c.CredentialBlobSize];
      Marshal.Copy(c.CredentialBlob, bytes, 0, c.CredentialBlobSize);
      return System.Text.Encoding.Unicode.GetString(bytes);
    } finally {
      CredFree(ptr);
    }
  }
  public static bool Delete(string target) { return CredDeleteW(target, 1, 0); }
}
'@
$action = $env:ROAN_KEYCHAIN_ACTION
if ($action -eq 'set') {
  if (-not [RoanCred]::Write($env:ROAN_KEYCHAIN_TARGET, $env:ROAN_KEYCHAIN_USER, $env:ROAN_KEYCHAIN_SECRET)) { exit 1 }
} elseif ($action -eq 'get') {
  $value = [RoanCred]::Read($env:ROAN_KEYCHAIN_TARGET)
  if ($null -eq $value -or $value.Length -eq 0) { exit 44 }
  [Console]::Out.Write($value)
} elseif ($action -eq 'delete') {
  if (-not [RoanCred]::Delete($env:ROAN_KEYCHAIN_TARGET)) { exit 44 }
}
`

async function windowsCredential(
  action: 'set' | 'get' | 'delete',
  secret?: string
): Promise<string | null> {
  const encoded = Buffer.from(WINDOWS_CRED_SCRIPT, 'utf16le').toString('base64')
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    ROAN_KEYCHAIN_ACTION: action,
    ROAN_KEYCHAIN_TARGET: ROAN_KEYCHAIN_SERVICE,
    ROAN_KEYCHAIN_USER: ROAN_KEYCHAIN_ACCOUNT
  }
  if (action === 'set') {
    env.ROAN_KEYCHAIN_SECRET = secret ?? ''
  }
  try {
    const { stdout } = await execFileAsync(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded],
      { timeout: 20_000, env, windowsHide: true }
    )
    if (action === 'get') {
      const key = stdout.trim()
      return key.length > 0 ? key : null
    }
    return null
  } catch {
    return null
  }
}

function linuxKeyPath(): string {
  return join(app.getPath('userData'), LINUX_KEY_FILE)
}

async function linuxSave(key: string): Promise<void> {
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
  await fs.writeFile(linuxKeyPath(), encrypted, { mode: 0o600 })
}

async function linuxLoad(): Promise<string | null> {
  try {
    const encrypted = await fs.readFile(linuxKeyPath())
    if (!safeStorage.isEncryptionAvailable()) {
      return null
    }
    return safeStorage.decryptString(encrypted)
  } catch {
    return null
  }
}

async function linuxDelete(): Promise<void> {
  try {
    await fs.unlink(linuxKeyPath())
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

type LoadedKey = { key: string | null; source: RoanKeychainSource; email?: string; role?: string }
const NO_KEY: LoadedKey = { key: null, source: 'none' }
const CREDENTIAL_PREFIX = 'roan-v1.'

export async function saveRoanKey(credential: RoanCredential): Promise<void> {
  if (!credential.key.trim()) {
    throw new Error(translateMain('roan.enterAKey', 'Enter a key'))
  }
  // 凭据和签发服务器原子保存。只将安全字符送入 macOS security 的标准输入。
  const value = CREDENTIAL_PREFIX + Buffer.from(JSON.stringify(credential)).toString('base64url')
  if (process.platform === 'darwin') {
    await darwinSave(value)
  } else if (process.platform === 'win32') {
    await windowsCredential('set', value)
    if ((await windowsCredential('get')) !== value) {
      throw new Error(
        translateMain(
          'roan.cantSaveToWindowsCredentialManager',
          'Can’t save to Windows Credential Manager'
        )
      )
    }
  } else {
    await linuxSave(value)
  }
}

export async function loadRoanKey(baseUrl?: string): Promise<LoadedKey> {
  baseUrl ??= await readRoanBaseUrl()
  const envKey = testKeyFromEnv()
  if (envKey && baseUrl === resolveRoanBaseUrl()) {
    return { key: envKey, source: 'env' }
  }
  const value =
    process.platform === 'darwin'
      ? await darwinLoad()
      : process.platform === 'win32'
        ? await windowsCredential('get')
        : await linuxLoad()
  if (!value) {
    return NO_KEY
  }
  if (!value.startsWith(CREDENTIAL_PREFIX)) {
    // 0.1.3 的旧凭据没有签发地址。仅沿用原设置，切服要先完成网页授权。
    return (await readRoanBaseUrl()) === baseUrl && !process.env.ROAN_SCHEDULER_URL
      ? { key: value, source: 'keychain' }
      : NO_KEY
  }
  try {
    const stored = JSON.parse(
      Buffer.from(value.slice(CREDENTIAL_PREFIX.length), 'base64url').toString()
    ) as RoanCredential
    if (stored.baseUrl !== baseUrl || typeof stored.key !== 'string' || !stored.key) {
      return NO_KEY
    }
    return { key: stored.key, source: 'keychain', email: stored.email, role: stored.role }
  } catch {
    return NO_KEY
  }
}

export async function deleteRoanKey(): Promise<void> {
  if (process.platform === 'darwin') {
    await darwinDelete()
  } else if (process.platform === 'win32') {
    await windowsCredential('delete')
  } else {
    await linuxDelete()
  }
}

export function redactKey(text: string, key: string | null): string {
  if (!key || key.length < 6) {
    return text
  }
  return text.split(key).join('[redacted]')
}
