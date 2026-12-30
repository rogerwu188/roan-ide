import { evaluateRoandActivation, type RoandActivationVerdict } from './roand-activation-gate'
import { roandActivationTransactionRoot } from './roand-activation-transaction'
import type { RoandReadinessParse } from '../install/roand-remote-launch'
import {
  launchRoandAndAwaitReadiness,
  type RoandRemoteExecTarget
} from '../install/roand-remote-runtime-control'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'

type CandidateLaunchTarget = Parameters<typeof launchRoandAndAwaitReadiness>[0] &
  RoandRemoteExecTarget & {
    remoteHome: string
    nodePath: string
    userDataDir: string
    bindHost: string
    port: number
  }

/** Rethrow unconfirmed SSH cleanup: it provides no candidate evidence and must never mean rejection. */
export async function launchAndJudgeRoandSlot(
  options: CandidateLaunchTarget,
  slot: { remoteInstallDir: string; fullVersion: string; buildHash: string }
): Promise<{ verdict: RoandActivationVerdict; launchError: unknown }> {
  let parsed: RoandReadinessParse | null = null
  let launchError: unknown
  try {
    parsed = await launchRoandAndAwaitReadiness(options, {
      remoteInstallDir: slot.remoteInstallDir,
      nodePath: options.nodePath,
      fullVersion: slot.fullVersion,
      userDataDir: options.userDataDir,
      bindHost: options.bindHost,
      port: options.port,
      activationRoot: roandActivationTransactionRoot(options.host, options.remoteHome)
    })
  } catch (error) {
    if (isUnconfirmedSshCommandTermination(error)) {
      throw error
    }
    launchError = error
  }
  const verdict = evaluateRoandActivation(parsed?.state === 'ready' ? parsed.readiness : null, {
    buildHash: slot.buildHash,
    fullVersion: slot.fullVersion
  })
  return { verdict, launchError }
}
