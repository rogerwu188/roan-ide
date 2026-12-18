import type { RoanRuntimeService } from '../../runtime/roan-runtime'
import type { RoandFeatureReadiness } from '../../runtime/rpc/startup/roand-readiness'
import { placeUnshownLiveTerminalsBestEffort } from '../../runtime/terminal/adoption/unshown-live-terminal-placement'
import type { createRoandStartupTiming } from '../diagnostics/roand-startup-timing'

/** Restored orchestration authority, the legacy terminal reconcile and unshown placement, in order. */
export async function restoreRoandTerminalAuthority(
  runtime: RoanRuntimeService,
  timed: ReturnType<typeof createRoandStartupTiming>['time'],
  readiness: RoandFeatureReadiness
): Promise<void> {
  await timed('orchestration', () => runtime.refreshRestoredOrchestrationAuthority())
  readiness.open('orchestration')
  // Terminal inventory stays on the critical path: no latch, every client needs it at connect.
  await timed('reconcile-terminals', () => runtime.reconcileLegacyWorkerTerminals())
  // Off the critical path: it waits for chat continuations and reports what they left.
  void runtime.reportWorkerStopsAcrossRestartOnce()

  await placeUnshownLiveTerminalsBestEffort(runtime)

  readiness.open('unshownPlacement')
}
