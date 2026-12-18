import type { RoandManagedStopRequest } from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { persistRoandDaemonRetirementRecord } from './roand-completed-stop-receipt'
import type { RoandDaemonRetirement } from '../../daemon/roand-daemon-retirement'
import { stopRoandAutomationScheduler } from '../../host-runtime/roand-automations'
import { holdRoandTerminalAdmissionUntilExit } from './roand-stop-terminal-admission'
import { markHostShuttingDown } from '../../../startup/quit/host-shutdown-state'

// Keep daemon imports lazy so entry loading cannot initialize native code.
async function retireLazily(signal?: AbortSignal): Promise<RoandDaemonRetirement> {
  const { retireRoandDaemonIfIdle } = await import('../../daemon/roand-daemon-retirement')
  return retireRoandDaemonIfIdle(signal ? { signal } : {})
}

/** Record managed-stop outcomes without vetoing the stop. */
export async function prepareRoandManagedStop(
  request: RoandManagedStopRequest,
  retire: (signal?: AbortSignal) => Promise<RoandDaemonRetirement> = retireLazily,
  stopAutomations: () => void = stopRoandAutomationScheduler,
  holdTerminalAdmission: () => void = holdRoandTerminalAdmissionUntilExit,
  signal?: AbortSignal
): Promise<void> {
  // Shutting down from here, before the drain, so nothing gated on it starts during retirement.
  markHostShuttingDown()
  // Fence spawns before potentially slow daemon retirement.
  holdTerminalAdmission()
  // Stop dispatch before census so new runs cannot race shutdown.
  stopAutomations()
  if (!request.retireIdleDaemon || signal?.aborted) {
    return
  }
  const outcome = await retire(signal).catch((error: unknown): RoandDaemonRetirement => ({
    retirement: 'unverifiable',
    liveSessions: null,
    reason: `Retirement failed: ${error instanceof Error ? error.message : String(error)}`
  }))
  // Late completion after the bounded prepare budget elapsed must not write stale receipts.
  if (signal?.aborted) {
    return
  }
  try {
    persistRoandDaemonRetirementRecord(request, outcome)
  } catch (error) {
    // Missing retirement records remain unverifiable to the completion reader.
    console.error('[roand] could not record daemon retirement:', error)
  }
}
