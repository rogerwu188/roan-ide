import type { Store } from '../../persistence/loading-store/store'
import type { RoanRuntimeService } from '../../runtime/roan-runtime'
import type { AutomationService } from '../../automations/automation-service'
import { createRuntimeAutomationService } from '../../automations/runtime-automation-service'
import type { RoandUsageClients } from './roand-usage-service'
import { isFinalAutomationRunStatus } from '../../../shared/automations/history/automation-run'

type AutomationStore = Pick<Store, 'listAutomations' | 'listAutomationRuns'>

let stopScheduler: (() => void) | null = null

export function startRoandAutomations(
  runtime: RoanRuntimeService,
  store: Store,
  usage: RoandUsageClients,
  registerCleanup: (cleanup: () => void) => void
): AutomationService {
  const service = createRuntimeAutomationService({
    store,
    runtime,
    ...usage,
    allowRemoteHostScheduling: true
  })
  stopScheduler = () => service.stop()
  // Stop before final profile flush so runs cannot persist afterward.
  registerCleanup(() => service.stop())
  service.start()
  return service
}

export function stopRoandAutomationScheduler(): void {
  stopScheduler?.()
}

/** Pending schedules/runs must keep the host alive. */
export function roandAutomationsKeepHostBusy(store: AutomationStore): boolean {
  return (
    store.listAutomations().some((automation) => automation.enabled) ||
    store.listAutomationRuns().some((run) => !isFinalAutomationRunStatus(run.status))
  )
}
