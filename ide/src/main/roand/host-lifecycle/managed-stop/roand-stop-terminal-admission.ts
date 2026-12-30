import {
  TerminalUpdateAdmissionClosedError,
  type TerminalUpdateAdmission
} from '../../../runtime/terminal/stop/terminal-update-admission'
import type { RoandManagedStopRequest } from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'

let runningTerminalAdmission: TerminalUpdateAdmission | null = null
// Shutdown can begin before the runtime binds terminal admission.
let stopBegan = false

export function bindRoandStopTerminalAdmission(admission: TerminalUpdateAdmission): void {
  runningTerminalAdmission = admission
  if (stopBegan) {
    admission.holdUntilExit()
  }
}

export function holdRoandTerminalAdmissionUntilExit(): void {
  stopBegan = true
  runningTerminalAdmission?.holdUntilExit()
}

/** The runtime's bound terminal admission gate; null before the runtime binds it. */
export function getRoandStopTerminalAdmission(): TerminalUpdateAdmission | null {
  return runningTerminalAdmission
}

export function roandProviderSpawnAdmission(): (() => Promise<() => void>) | undefined {
  return runningTerminalAdmission || stopBegan ? admitRoandProviderRelaySpawn : undefined
}

export async function admitRoandProviderRelaySpawn(): Promise<() => void> {
  if (stopBegan || !runningTerminalAdmission) {
    throw new TerminalUpdateAdmissionClosedError()
  }
  return (await runningTerminalAdmission.admit(undefined)).release
}

export function ownsRoandStopAdmissionFence(request: RoandManagedStopRequest): boolean {
  return (
    request.admissionDeadline === undefined ||
    runningTerminalAdmission?.ownsFence(request.transactionId, request.admissionDeadline) === true
  )
}
