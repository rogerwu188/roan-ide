import { app } from 'electron'
import { join } from 'node:path'

let roanProfileDirectory: string | null = null

/** Browser profile ids repeat across ROAN IDE profiles ("default"), so their extension data lives per ROAN IDE profile. */
export function configureBrowserExtensionProfileDataDirectory(profileDirectory: string): void {
  roanProfileDirectory = profileDirectory
}

/** Root of the per-browser-profile extension stores (sync storage, grants and state, DNR). */
export function getBrowserExtensionProfileDataDirectory(): string {
  return join(roanProfileDirectory ?? app.getPath('userData'), 'browser-extensions')
}
