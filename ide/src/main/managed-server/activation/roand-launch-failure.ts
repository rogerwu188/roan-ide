import { RoandWindowsLaunchFailedError } from '../install/roand-remote-launch-windows'
import { RoandLaunchReadinessError } from './roand-active-readiness'

/** A launch that ended a run: it never became ready, or the host reported it could not start. */
export function isRoandLaunchFailure(error: unknown): error is Error {
  return (
    error instanceof RoandLaunchReadinessError || error instanceof RoandWindowsLaunchFailedError
  )
}

/** Only a readiness failure had a running roand, whose death the next roand will report. */
export function roandLaunchFailureRanProcess(error: Error): boolean {
  return error instanceof RoandLaunchReadinessError
}
