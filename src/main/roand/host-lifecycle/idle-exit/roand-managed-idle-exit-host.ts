import { getAppEnvironment } from '../../../../shared/app-lifecycle/app-environment'
import type { RuntimeRpcClientActivity } from '../../../runtime/rpc/server/runtime-rpc'
import type { RoandIdleExitEvidence } from './roand-idle-exit-monitor'
import {
  activationFenceExists,
  createRoandIdleProbes,
  installRoandManagedIdleExit,
  resolveRoandManagedIdleExit,
  type RoandManagedIdleExitConfig,
  type RoandManagedIdleExitPorts
} from './roand-managed-idle-exit'
import type { RoandDaemonRetirement } from '../../daemon/roand-daemon-retirement'
import { recoverDaemonAfterCancelledIdleStop } from '../../daemon/roand-idle-stop-daemon-recovery'
import {
  consumeRoandIdleStopRecord,
  discardRoandIdleStopRecord,
  writeRoandIdleStopRecord
} from './roand-idle-stop-record'
import type { RoandShutdownTrigger } from '../roand-lifecycle'
import {
  idleStopMayReleaseWslHolder,
  requestRoandWslHolderRelease,
  withdrawRoandWslHolderRelease
} from '../../instance-lock/roand-wsl-holder-release'
import type { RoandIdleStopRecord } from '../../../../shared/remote-runtime/roand-lifecycle/roand-idle-exit'
import { getStructuredAgentSessionHost } from '../../../native-chat/agent-session-wire/host/structured-agent-session-registry'

let requestIdleShutdown: RoandShutdownTrigger | null = null

/** Signal handling binds later; the quiet period must outlast the startup gap. */
export function bindRoandIdleShutdown(request: RoandShutdownTrigger): void {
  requestIdleShutdown = request
}

type RoandIdleExitRuntimePorts = {
  rpc: { readClientActivity(): RuntimeRpcClientActivity; fenceForIdleStop(): void }
  agentStates: () => readonly { state: string }[]
  hasStagedMigration: () => boolean
  automationsBusy: () => boolean
  emulatorsBusy: () => Promise<boolean>
  /** Stop the monitor before recording signal-driven shutdown. */
  registerCleanup: (cleanup: () => void) => void
}

/** Under the startup lock, consume previous idle-stop evidence before this run can overwrite it. */
export function beginRoandIdleExit(userDataPath: string): {
  previousIdleStop: RoandIdleStopRecord | null | undefined
  start: (ports: RoandIdleExitRuntimePorts) => Promise<void>
} {
  withdrawRoandWslHolderRelease(userDataPath)
  const config = resolveRoandManagedIdleExit(process.env)
  if (!config) {
    return { previousIdleStop: undefined, start: async () => {} }
  }
  const previousIdleStop = consumeRoandIdleStopRecord(userDataPath)
  if (previousIdleStop) {
    console.error(`[roand] the previous run stopped idle at ${previousIdleStop.stoppedAt}`)
  }
  const version = getAppEnvironment().getVersion()
  return {
    previousIdleStop,
    start: (ports) => startRoandManagedIdleExit({ ...ports, config, userDataPath, version })
  }
}

async function startRoandManagedIdleExit(
  input: RoandIdleExitRuntimePorts & {
    config: RoandManagedIdleExitConfig
    userDataPath: string
    version: string
  }
): Promise<void> {
  const { getLocalPtyProvider } = await import('../../../ipc/pty/provider/registry')
  const { getCurrentDaemonPid, getDaemonEndpointFacts, isDaemonTerminalAdmissionClosed } =
    await import('../../../daemon/providers/lifecycle/daemon-provider-state')
  const { countLiveRoandDaemonSessions, retireRoandDaemonIfIdle } =
    await import('../../daemon/roand-daemon-retirement')
  const idleRecord = createIdleStopRecordOwnership(input.userDataPath)
  const hasChatProviders = (): boolean =>
    (getStructuredAgentSessionHost()?.chatSessionCount() ?? 0) > 0
  const ports: RoandManagedIdleExitPorts = {
    readClientActivity: () => input.rpc.readClientActivity(),
    listTerminals: () => getLocalPtyProvider().listProcesses(),
    countDaemonSessions: countLiveRoandDaemonSessions,
    hasDaemon: () => getDaemonEndpointFacts() !== null,
    agentStates: input.agentStates,
    hasChatProviders,
    hasStagedMigration: input.hasStagedMigration,
    automationsBusy: input.automationsBusy,
    emulatorsBusy: input.emulatorsBusy,
    activationFenceExists
  }
  // Client/terminal evidence is already checked; recheck other work exit would destroy.
  const nonTerminalWorkProbes = createRoandIdleProbes(input.config, ports).filter(
    (probe) => probe.name !== 'clients' && probe.name !== 'terminals'
  )
  const hasNonTerminalWork = async (): Promise<boolean> => {
    for (const probe of nonTerminalWorkProbes) {
      if (
        (await Promise.resolve()
          .then(probe.read)
          .catch(() => 'unverifiable')) !== 'idle'
      ) {
        return true
      }
    }
    return false
  }
  const dispose = installRoandManagedIdleExit({
    config: input.config,
    ports,
    stop: async (evidence) => {
      // Replacement must target only the daemon incarnation that agreed to retire.
      const retiringPid = getCurrentDaemonPid()
      const outcome = await stopForIdle(input, evidence, retireRoandDaemonIfIdle)
      // Clients/providers can return while the retirement reply is pending.
      const activity = input.rpc.readClientActivity()
      if (
        hasChatProviders() ||
        activity.openConnections > 0 ||
        activity.requestsInFlight > 0 ||
        activity.lastRequestAt > evidence.quietSince
      ) {
        discardRoandIdleStopRecord(input.userDataPath)
        const daemon = await recoverDaemonAfterCancelledIdleStop(outcome, {
          admissionClosed: isDaemonTerminalAdmissionClosed,
          retireAgain: () => retireRoandDaemonIfIdle(),
          replaceDaemon: async () => {
            if (retiringPid === null) {
              throw new Error('the retiring daemon never identified itself')
            }
            const { restartDaemon } =
              await import('../../../daemon/providers/lifecycle/daemon-provider-restart')
            await restartDaemon({ expectedDaemonPid: retiringPid, endpointMayBeGone: true })
          }
        })
        if (daemon === 'serving' || (await hasNonTerminalWork())) {
          return false
        }
        commitIdleStop(input.rpc, idleRecord)
        return true
      }
      if (idleStopMayReleaseWslHolder(process.env, outcome)) {
        try {
          requestRoandWslHolderRelease(input.userDataPath)
        } catch (error) {
          console.error('[roand] could not release the WSL distro holder:', error)
        }
      }
      // Same turn as the check above: no request can slip in between and be lost to the exit.
      commitIdleStop(input.rpc, idleRecord)
      return true
    }
  })
  input.registerCleanup(() => {
    dispose()
    idleRecord.onShutdown()
  })
}

/** Stop, then fence admission in the same turn (cleanup starts a microtask later), only when
 *  this idle stop owns the stop: a SIGTERM stop already under way is no idle stop. */
function commitIdleStop(
  rpc: RoandIdleExitRuntimePorts['rpc'],
  idleRecord: ReturnType<typeof createIdleStopRecordOwnership>
): void {
  if (idleRecord.requestShutdown(requestIdleShutdown)) {
    rpc.fenceForIdleStop()
  }
}

/** Discard failed, overdue and externally superseded idle stops, including cleanup before request completion. */
export function createIdleStopRecordOwnership(userDataPath: string): {
  requestShutdown(request: RoandShutdownTrigger | null): boolean
  onShutdown(): void
} {
  let idleOwnsStop = false
  // The holder release rides on the idle stop: a stop that is not idle must not end the distro.
  const discard = (): void => {
    discardRoandIdleStopRecord(userDataPath)
    withdrawRoandWslHolderRelease(userDataPath)
  }
  return {
    requestShutdown: (request) => {
      // Cleanup may run before the trigger returns, so establish ownership first.
      idleOwnsStop = true
      if (request?.('idle', discard) !== true) {
        idleOwnsStop = false
        discard()
      }
      return idleOwnsStop
    },
    onShutdown: () => {
      if (!idleOwnsStop) {
        discard()
      }
    }
  }
}

async function stopForIdle(
  input: { userDataPath: string; version: string },
  evidence: RoandIdleExitEvidence,
  retireDaemon: () => Promise<RoandDaemonRetirement>
): Promise<RoandDaemonRetirement> {
  console.error(`[roand] stopping: no client, terminal or job for ${evidence.timeoutMs}ms`)
  try {
    writeRoandIdleStopRecord(input.userDataPath, evidence, input.version)
  } catch (error) {
    console.error('[roand] could not record the idle stop:', error)
  }
  // Only the daemon’s atomic empty census can authorize retirement.
  const outcome = await retireDaemon().catch((error: unknown): RoandDaemonRetirement => ({
    retirement: 'unverifiable',
    liveSessions: null,
    reason: String(error)
  }))
  console.error(
    `[roand] terminal daemon on idle stop: ${outcome.retirement}${outcome.reason ? ` (${outcome.reason})` : ''}`
  )
  return outcome
}
