/** Desktop main publishes managed-server actions for runtime RPC; headless hosts without a registry advertise none. */
import type {
  RoandManagedPastLiveTerminals,
  RoandManagedCancelStopResult,
  RoandManagedDeployResult,
  RoandManagedForgetResult,
  RoandManagedRecoveryResult,
  RoandManagedRollbackResult,
  RoandManagedRuntimeStatus,
  RoandManagedStopResult
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'

export type ManagedServerActions = {
  /** `terminalCensus: false` reports terminals as uncounted instead of asking the server. */
  status: (
    selector: string,
    options?: { terminalCensus?: boolean }
  ) => Promise<RoandManagedRuntimeStatus>
  update: (
    selector: string,
    force: boolean,
    pastLiveTerminals?: RoandManagedPastLiveTerminals,
    /** With force, accepts that terminals roand runs itself end when the census cannot count them. */
    endInProcessTerminals?: boolean
  ) => Promise<RoandManagedDeployResult>
  rollback: (selector: string) => Promise<RoandManagedRollbackResult>
  /** `acceptChangedState` restores the snapshot over state a rejected build changed. */
  recover: (selector: string, acceptChangedState?: boolean) => Promise<RoandManagedRecoveryResult>
  stop: (selector: string) => Promise<RoandManagedStopResult>
  cancelStop: (selector: string) => Promise<RoandManagedCancelStopResult>
  forget: (selector: string) => Promise<RoandManagedForgetResult>
  /** Forget only while another saved entry still manages the same server. */
  forgetRedundant: (selector: string) => Promise<RoandManagedForgetResult>
}

let registered: ManagedServerActions | null = null

export function registerManagedServerActions(actions: ManagedServerActions | null): void {
  registered = actions
}

export function getManagedServerActions(): ManagedServerActions | null {
  return registered
}
