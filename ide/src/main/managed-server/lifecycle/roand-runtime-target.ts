import type { NodeRuntimeTarget } from '../../../shared/node-runtime/node-runtime-pin'
import { resolveRoandDeploymentTargetFacts } from '../install/roand-deployment-target'
import { RoandHostUnsupportedError } from '../../roand/diagnostics/roand-host-unavailable'
import type { RoandHostTransport } from '../install/roand-host-transport'
import { pinnedRuntimeTargetForHost } from '../install/pinned-runtime-host-target'
import type { RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'

/** Lets a caller that knows the host kind add its own fix; the message is the one SSH shows. */
export class RoandHostGlibcUnsupportedError extends RoandHostUnsupportedError {
  constructor(target: string, glibc: string) {
    super(`No ROAN IDE runtime supports ${target} with glibc ${glibc}.`)
  }
}

export async function resolveRoandRuntimeTarget(options: {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  signal?: AbortSignal
  exec?: (command: string) => Promise<string>
}): Promise<NodeRuntimeTarget> {
  const facts = await resolveRoandDeploymentTargetFacts(options)
  const target = pinnedRuntimeTargetForHost(facts)
  if (!target) {
    const glibc = facts.glibc ? `${facts.glibc.major}.${facts.glibc.minor}` : 'unknown'
    throw new RoandHostGlibcUnsupportedError(facts.target, glibc)
  }
  return target
}
