/**
 * Lets a WSL distro stop once its roand idle-stops with nothing left to keep (R40). The desktop's
 * holder keeps the distro up; it reads this request and ends after roand's pid exits.
 */
import { rmSync } from 'node:fs'
import { join } from 'node:path'
import { ROAND_WSL_HOLDER_RELEASE_FILENAME } from '../../../shared/remote-runtime/roand-lifecycle/roand-idle-exit'
import { writeSecureFile } from '../../../shared/secure-storage/secure-file'
import { ROAND_WSL_HOST_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'
import type { RoandDaemonRetirement } from '../daemon/roand-daemon-retirement'

export function roandWslHolderReleasePath(userDataPath: string): string {
  return join(userDataPath, ROAND_WSL_HOLDER_RELEASE_FILENAME)
}

/**
 * Only a WSL-host launch has a holder, and only a daemon that proved itself empty and left shows
 * no terminal would die with the distro. Why the launch marker: a setsid'd roand may lack WSL_DISTRO_NAME.
 */
export function idleStopMayReleaseWslHolder(
  env: NodeJS.ProcessEnv,
  daemon: RoandDaemonRetirement
): boolean {
  return env[ROAND_WSL_HOST_ENV] === '1' && daemon.retirement === 'retired'
}

export function requestRoandWslHolderRelease(userDataPath: string, pid = process.pid): void {
  writeSecureFile(roandWslHolderReleasePath(userDataPath), `${pid}\n`)
}

/**
 * A starting roand may be given work, so any earlier request no longer stands. WSL-host launches
 * only; never throws, so a locked or unwritable data root cannot fail a start or a stop.
 */
export function withdrawRoandWslHolderRelease(
  userDataPath: string,
  env: NodeJS.ProcessEnv = process.env
): void {
  if (env[ROAND_WSL_HOST_ENV] !== '1') {
    return
  }
  try {
    rmSync(roandWslHolderReleasePath(userDataPath), { force: true })
  } catch (error) {
    console.error('[roand] could not withdraw the WSL holder release request:', error)
  }
}
