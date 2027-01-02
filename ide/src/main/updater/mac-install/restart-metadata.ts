import { app } from 'electron'
export type DesktopRestartCommitMetadata = {
  sourceVersion: string
  targetVersion: string
  userDataDir?: string
}

export function macRestartMetadata(
  pendingVersion: string
): DesktopRestartCommitMetadata | undefined {
  if (process.platform !== 'darwin' || !app.isPackaged || process.argv.includes('--serve')) {
    return undefined
  }
  const sourceVersion = app.getVersion()
  return pendingVersion && pendingVersion !== sourceVersion
    ? {
        sourceVersion,
        targetVersion: pendingVersion,
        ...(app.commandLine.getSwitchValue('user-data-dir')
          ? { userDataDir: app.getPath('userData') }
          : {})
      }
    : undefined
}
