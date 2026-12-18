import { RoanRuntimeRpcServer } from '../../runtime/rpc/server/runtime-rpc'
import type { RoanRuntimeService } from '../../runtime/roan-runtime'
import type { RoandOptions } from '../serve-startup/roand-start-contract'
import { roandCandidateUncommitted } from '../host-lifecycle/roand-supervisor-channel'
import { resolveRoandWebClientRoot } from '../serve-startup/roand-command-arguments'
import {
  clearDesktopRuntimeFallbackPort,
  roandWsPortOptions
} from '../serve-startup/roand-ws-port-policy'

export function createRoandRuntimeRpcServer(
  runtime: RoanRuntimeService,
  userDataPath: string,
  options: RoandOptions,
  bindHost: string,
  onRemoteRuntimeClientReady?: () => void
): RoanRuntimeRpcServer {
  clearDesktopRuntimeFallbackPort(userDataPath)
  return new RoanRuntimeRpcServer({
    runtime,
    userDataPath,
    enableWebSocket: true,
    fenceUntilCommitted: roandCandidateUncommitted(),
    // Pin operator exposure across restarts; pairing must not silently widen a loopback bind.
    pinnedBindHost: bindHost,
    onRemoteRuntimeClientReady: onRemoteRuntimeClientReady && {
      notify: onRemoteRuntimeClientReady,
      includeForwardedPairings: Boolean(options.pairingAddress)
    },
    serveNetworkSources: {
      allowPublic: options.allowPublic === true,
      refusePublic: options.refusePublic === true,
      pairingAddress: options.pairingAddress ?? null
    },
    webClientRoot: resolveRoandWebClientRoot(options.webClientRoot),
    ...roandWsPortOptions(options.port)
  })
}
