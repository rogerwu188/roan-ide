import type { ProviderProcessSpawner } from '../../provider-process/provider-process-spawn'
import type { ProviderProcessLaunch } from '../../provider-process/provider-process-launch'
import { createClaudeChildTreeReaper } from '../../claude/child-process/claude-agent-sdk-exit-proof'
import { spawnManagedProviderProcess } from '../../provider-process/managed-provider-process'
import type { CodexLiveLaunch } from '../../roan/live/codex-live'
import {
  directProviderSpawnAdmission,
  spawnWithProviderAdmission
} from '../../provider-relay/provider-relay-route'
import {
  keptInitializeResult,
  openRelayedCodexAppServer,
  type CodexAppServerRelayAs
} from './codex-app-server-relay'

// Structured chat needs a persistent transport for approvals and streamed turns.
export type CodexAppServerLaunch = ProviderProcessLaunch & { live?: CodexLiveLaunch }

export async function launchCodexTransport(
  launch: CodexAppServerLaunch,
  spawnImpl: ProviderProcessSpawner,
  relayAs?: CodexAppServerRelayAs
) {
  // Answers to this app's own requests pass a reattach's hold; everything else waits for the chat.
  let requestFloor = Number.POSITIVE_INFINITY
  const live = launch.live
    ? await (
        await import('../../roan/live/codex-live')
      ).prepareCodexLive(launch.live, launch.cwd, launch.env ?? {})
    : null
  const relayed =
    relayAs && !live ? await openRelayedCodexAppServer(launch, relayAs, () => requestFloor) : null
  const direct = () =>
    spawnManagedProviderProcess(launch, {
      spawnImpl,
      site: 'codex-app-server-teardown'
    })
  const admit = directProviderSpawnAdmission()
  const managed =
    live?.managed ??
    relayed?.managed ??
    (admit ? await spawnWithProviderAdmission(admit, direct) : direct())
  const { child } = managed
  // The daemon reaps a relayed agent's group itself.
  const tree = relayed
    ? undefined
    : createClaudeChildTreeReaper(child, {
        site: 'codex-app-server-child-close',
        exited: () => managed.rootVerdict === 'exited',
        supervised: managed.supervised
      })
  const keptInitialize = relayed?.reattached === true ? keptInitializeResult(relayed.child) : null
  requestFloor = relayed?.child.attachResult?.maxClientRequestId ?? 0

  return { live, relayed, managed, tree, keptInitialize, requestFloor }
}
