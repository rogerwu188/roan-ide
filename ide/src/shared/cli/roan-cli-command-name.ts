import { getAppEnvironment, hasAppEnvironment } from '../app-lifecycle/app-environment'

export function getRoanCliCommandNameForPlatform(platform: NodeJS.Platform): string {
  if (platform === 'linux') {
    return 'roan-ide'
  }
  if (platform === 'win32') {
    return 'roan.cmd'
  }
  return 'roan'
}

/** The GNOME-conflict `roan-ide` rename is desktop-only: SSH relays and headless ROAN IDE servers put plain `roan` on PATH. */
export function skipsLinuxRoanCliRename(isRemote: boolean | undefined): boolean {
  if (isRemote) {
    return true
  }
  // Only a headless server publishes its own launcher; Windows ones (WSL launches) keep the rename.
  const launcher = hasAppEnvironment() ? getAppEnvironment().getCliLauncherPath?.() : null
  return launcher?.endsWith('/roan') ?? false
}
