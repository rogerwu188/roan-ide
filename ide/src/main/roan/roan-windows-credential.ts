import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
const execFileAsync = promisify(execFile)
export const ROAN_KEYCHAIN_ACCOUNT = 'roan-personal-key'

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

export async function windowsCredential(
  service: string,
  action: 'set' | 'get' | 'delete',
  secret?: string
): Promise<string | null> {
  const encoded = Buffer.from(WINDOWS_CRED_SCRIPT, 'utf16le').toString('base64')
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    ROAN_KEYCHAIN_ACTION: action,
    ROAN_KEYCHAIN_TARGET: service,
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
