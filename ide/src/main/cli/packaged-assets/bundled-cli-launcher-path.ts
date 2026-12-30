import { join } from 'node:path'

// Why `roan-ide` on Linux: GNOME ROAN IDE ships /usr/bin/roan, so the CLI never claims that name.
export const LINUX_CLI_COMMAND_NAME = 'roan-ide'

// Keep path-only callers independent of cli-installer's Electron dependency.
export function getBundledLauncherPath(
  platform: NodeJS.Platform,
  resourcesPath: string
): string | null {
  if (platform === 'darwin') {
    return join(resourcesPath, 'bin', 'roan')
  }
  if (platform === 'linux') {
    return join(resourcesPath, 'bin', LINUX_CLI_COMMAND_NAME)
  }
  if (platform === 'win32') {
    return join(resourcesPath, 'bin', 'roan.exe')
  }
  return null
}
