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

async function darwinSave(key: string): Promise<void> {
  await execFileAsync(
    '/usr/bin/security',
    [
      'add-generic-password',
      '-U',
      '-a',
      ROAN_KEYCHAIN_ACCOUNT,
      '-s',
      ROAN_KEYCHAIN_SERVICE,
      '-l',
      'ROAN IDE 调度中心个人密钥',
      '-w',
      key
    ],
    { timeout: 15_000 }
  )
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
    throw new Error('系统密钥存储不可用，无法保存密钥')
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

export async function saveRoanKey(key: string): Promise<void> {
  const trimmed = key.trim()
  if (!trimmed) {
    throw new Error('密钥不能为空')
  }
  if (process.platform === 'darwin') {
    await darwinSave(trimmed)
  } else if (process.platform === 'win32') {
    const ok = await windowsCredential('set', trimmed)
    // 写入失败时 windowsCredential 返回 null；用读取校验确认写入成功。
    if (ok !== null || (await windowsCredential('get')) !== trimmed) {
      throw new Error('写入 Windows Credential Manager 失败')
    }
  } else {
    await linuxSave(trimmed)
  }
}

export async function loadRoanKey(): Promise<{ key: string | null; source: RoanKeychainSource }> {
  const envKey = testKeyFromEnv()
  if (envKey) {
    return { key: envKey, source: 'env' }
  }
  if (process.platform === 'darwin') {
    const key = await darwinLoad()
    return key ? { key, source: 'keychain' } : { key: null, source: 'none' }
  }
  if (process.platform === 'win32') {
    const key = await windowsCredential('get')
    return key ? { key, source: 'keychain' } : { key: null, source: 'none' }
  }
  const key = await linuxLoad()
  return key ? { key, source: 'keychain' } : { key: null, source: 'none' }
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

/** 只展示前缀，绝不把完整密钥写入日志或界面。 */
export function keyPrefix(key: string | null): string | null {
  if (!key) {
    return null
  }
  if (key.length <= 10) {
    return `${key.slice(0, 2)}…`
  }
  return `${key.slice(0, 10)}…`
}

export function redactKey(text: string, key: string | null): string {
  if (!key || key.length < 6) {
    return text
  }
  return text.split(key).join('[redacted]')
}
