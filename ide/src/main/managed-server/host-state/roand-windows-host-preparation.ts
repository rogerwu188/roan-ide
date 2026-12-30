// Stage pinned Node and a content-addressed host script so Windows operations share verified bytes without replacing running clients' code.
import { join } from 'node:path'
import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import type { NodeRuntimeTarget } from '../../../shared/node-runtime/node-runtime-pin'
import { ensureRemoteRoandNodeRuntime } from '../install/roand-remote-node-runtime'
import {
  installRoandWindowsHostScript,
  roandRemoteBaseDir
} from '../install/roand-remote-windows-node'
import { materializeNodeRuntimeArchive } from '../../node-runtime/pinned-runtime-materializer'
import type { RoandHostTransport } from '../install/roand-host-transport'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'

export async function prepareWindowsRoandHost(options: {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  remoteHome: string
  serverTarget: NodeRuntimeTarget
  signal?: AbortSignal
}): Promise<void> {
  const baseDir = roandRemoteBaseDir(options.host, options.remoteHome)
  await ensureRemoteRoandNodeRuntime({
    conn: options.conn,
    host: options.host,
    // The runtime store is a sibling of slots; only this synthetic slot's parent is used.
    slotDir: joinRemotePath(options.host, baseDir, 'roand-host'),
    target: options.serverTarget,
    archivePath: () =>
      materializeNodeRuntimeArchive(
        options.serverTarget,
        join(getAppEnvironment().getPath('userData'), 'roand-artifacts'),
        { signal: options.signal }
      ),
    signal: options.signal
  })
  await installRoandWindowsHostScript(options, baseDir)
}
