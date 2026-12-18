import { ROAND_LAUNCHER_FILENAME } from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { ROAND_BUILD_HASH_FILENAME } from '../../../shared/remote-runtime/roand-distribution/roand-build-identity'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { execRoandRemote, type RoandRemoteExecTarget } from './roand-remote-runtime-control'
import { roandWindowsSlotOpCommand } from './roand-remote-windows-node'
import { remoteSha256Command } from './remote-sha256-command'
import { ROAND_BUILD_HASH_MARKER as BUILD_HASH_MARKER } from '../host-state/roand-windows-host-script'
import {
  isWindowsRemoteHost,
  joinRemotePath,
  type RemoteHostPlatform
} from '../../ssh/remote-host/ssh-remote-platform'

export async function readRemoteRoandBuildHash(
  target: RoandRemoteExecTarget,
  remoteInstallDir: string
): Promise<string> {
  const output = await execRoandRemote(
    target,
    remoteRoandBuildHashCommand(target.host, remoteInstallDir)
  )
  const match = output.match(new RegExp(`${BUILD_HASH_MARKER}\\s+([a-fA-F0-9]{16})`, 'u'))
  if (!match?.[1]) {
    throw new Error('Could not verify the installed roand build hash.')
  }
  return match[1].toLowerCase()
}

export function remoteRoandBuildHashCommand(
  host: RemoteHostPlatform,
  remoteInstallDir: string
): string {
  if (isWindowsRemoteHost(host)) {
    return roandWindowsSlotOpCommand(host, remoteInstallDir, 'build-hash', [
      joinRemotePath(host, remoteInstallDir, ROAND_LAUNCHER_FILENAME)
    ])
  }
  const buildHashPath = quotePosixShell(
    joinRemotePath(host, remoteInstallDir, ROAND_BUILD_HASH_FILENAME)
  )
  const standalonePath = quotePosixShell(joinRemotePath(host, remoteInstallDir, 'roand'))
  const path = quotePosixShell(joinRemotePath(host, remoteInstallDir, ROAND_LAUNCHER_FILENAME))
  // Prefer precomputed `.build-hash` for standalone Bun slots (avoids hashing a ~95 MB binary over SSH);
  // fall back to sha256sum/shasum on the launcher or standalone executable.
  return [
    `if [ -f ${standalonePath} ] && [ -r ${buildHashPath} ]; then`,
    `roan_hash=$(tr -d '\\r\\n' < ${buildHashPath});`,
    `case "$roan_hash" in [0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]) printf '%s %s\\n' ${quotePosixShell(BUILD_HASH_MARKER)} "$roan_hash"; exit 0;; esac; fi;`,
    `if [ -f ${standalonePath} ] && [ -r ${standalonePath} ]; then roan_target=${standalonePath};`,
    `elif [ -f ${path} ] && [ -r ${path} ]; then roan_target=${path}; else exit 1; fi;`,
    `roan_hash=$(${remoteSha256Command('"$roan_target"')});`,
    `case "$roan_hash" in [0-9a-fA-F][0-9a-fA-F]*) printf '%s %.16s\\n' ${quotePosixShell(BUILD_HASH_MARKER)} "$roan_hash";; esac`
  ].join(' ')
}
