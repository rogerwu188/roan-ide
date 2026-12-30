import type { App } from 'electron'

/**
 * Registers `roan://` with Windows, which NSIS installs leave unregistered; macOS reads it from
 * Info.plist and Linux packages from the desktop entry. Only packaged desktop launches register,
 * so dev, test and serve runs never take over the machine's handler.
 */
export function registerRoanProtocolClient(
  app: Pick<App, 'isPackaged' | 'isDefaultProtocolClient' | 'setAsDefaultProtocolClient'>,
  options: { platform: NodeJS.Platform; desktopLaunch: boolean }
): boolean {
  if (options.platform !== 'win32' || !app.isPackaged || !options.desktopLaunch) {
    return false
  }
  if (app.isDefaultProtocolClient('roan')) {
    return false
  }
  try {
    return app.setAsDefaultProtocolClient('roan')
  } catch (error) {
    console.warn('[protocol] Failed to register roan:// links:', error)
    return false
  }
}
