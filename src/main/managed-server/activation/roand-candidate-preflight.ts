import { errorMessage } from '../../../shared/errors/error-message'
import {
  RoandPreflightUnansweredError,
  preflightInstalledRoand
} from '../install/roand-remote-preflight'

type RoandCandidatePreflightFailure = {
  // A failed preflight is remembered as host incompatibility; an unanswered one is retried next connect.
  code: 'roand_candidate_preflight_failed' | 'roand_candidate_preflight_unanswered'
  failure: string
}

/** Preflight before any stop; asked to, the candidate also names the daemon generations under the served data root. */
export async function preflightRoandCandidate(
  options: Omit<Parameters<typeof preflightInstalledRoand>[0], 'probeDaemonsUnder'> & {
    userDataDir: string
  },
  probeDaemons: boolean
): Promise<
  { hostDaemonProtocols: readonly number[] | undefined } | RoandCandidatePreflightFailure
> {
  try {
    const answer = await preflightInstalledRoand({
      ...options,
      ...(probeDaemons ? { probeDaemonsUnder: options.userDataDir } : {})
    })
    return { hostDaemonProtocols: answer.liveDaemonProtocols ?? undefined }
  } catch (error) {
    options.signal?.throwIfAborted()
    return {
      code:
        error instanceof RoandPreflightUnansweredError
          ? 'roand_candidate_preflight_unanswered'
          : 'roand_candidate_preflight_failed',
      failure: `Candidate profile preflight failed; the incumbent was not stopped: ${errorMessage(error)}`
    }
  }
}
