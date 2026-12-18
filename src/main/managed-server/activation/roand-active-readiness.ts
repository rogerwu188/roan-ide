import { evaluateRoandActivation, type RoandActivationExpectation } from './roand-activation-gate'
import {
  roandLivenessProbeCommand,
  parseRoandLiveness,
  type RoandLaunchSpec,
  type RoandReadinessParse
} from '../install/roand-remote-launch'
import {
  execRoandRemote,
  launchRoandAndAwaitReadiness,
  type RoandRemoteExecTarget
} from '../install/roand-remote-runtime-control'
import {
  parseRoandReadinessWaitOutput,
  readRoandReadinessNowCommand
} from '../install/roand-remote-readiness-wait'
import type { ServeReadiness } from '../../server/serve-readiness'
import { withRoandLogTail } from '../install/roand-remote-log-tail'
import type { RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'

type RoandReadinessFailureVerdict = 'exited' | 'unverifiable' | 'rejected'

export class RoandActiveReadinessError extends Error {
  constructor(
    readonly verdict: RoandReadinessFailureVerdict,
    message: string
  ) {
    super(message)
    this.name = 'RoandActiveReadinessError'
  }
}

/** A launched roand that did not publish acceptable readiness; inspection failures stay the base error. */
export class RoandLaunchReadinessError extends RoandActiveReadinessError {
  constructor(
    verdict: RoandReadinessFailureVerdict,
    message: string,
    /** A setup deferral code, when the host proved why the launch failed. */
    readonly code?: string
  ) {
    super(verdict, message)
    this.name = 'RoandLaunchReadinessError'
  }
}

function gatedReadiness(
  parsed: RoandReadinessParse,
  expectation: RoandActivationExpectation,
  label: string
): ServeReadiness {
  const readiness = parsed.state === 'ready' ? parsed.readiness : null
  const verdict = evaluateRoandActivation(readiness, expectation)
  if (verdict.decision === 'reject') {
    throw new RoandActiveReadinessError(
      'rejected',
      `${label} failed its readiness check: ${verdict.reason}`
    )
  }
  if (!readiness) {
    throw new RoandActiveReadinessError(
      'rejected',
      `${label} passed activation without a readiness payload.`
    )
  }
  const coverage = roandDaemonCoverageRefusal(readiness)
  if (coverage) {
    throw new RoandActiveReadinessError('rejected', `${label} ${coverage}`)
  }
  return readiness
}

/** Require PTY self-test coverage, or handshake on platforms that cannot spawn-probe. Older slots without coverage metadata retain the identity-only gate. */
function roandDaemonCoverageRefusal(readiness: ServeReadiness): string | null {
  const health = readiness.health
  const coverage = health?.terminalDaemon?.selfTest?.coverage
  if (!health || coverage === undefined || coverage === 'pty-spawn') {
    return null
  }
  if (coverage === 'handshake' && health.platform === 'win32') {
    return null
  }
  return (
    `reported terminal-daemon coverage '${String(coverage)}', which does not prove a PTY can ` +
    `be created on ${health.platform}.`
  )
}

export async function probeActiveRoandReadiness(
  target: RoandRemoteExecTarget & { remoteInstallDir: string },
  expectation: RoandActivationExpectation
): Promise<ServeReadiness> {
  assertActiveRoandLive(
    await execRoandRemote(target, roandLivenessProbeCommand(target.host, target.remoteInstallDir)),
    expectation
  )
  return activeRoandReadinessFromOutput(
    target.host,
    await execRoandRemote(
      target,
      readRoandReadinessNowCommand(target.host, target.remoteInstallDir)
    ),
    expectation
  )
}

/** Throws unless the liveness probe's answer proves the active slot's process is running. */
export function assertActiveRoandLive(
  livenessOutput: string,
  expectation: RoandActivationExpectation
): void {
  const liveness = parseRoandLiveness(livenessOutput)
  if (liveness === 'DEAD') {
    throw new RoandActiveReadinessError(
      'exited',
      `roand ${expectation.fullVersion} is recorded active but its process has exited.`
    )
  }
  if (liveness === 'NEVER_LAUNCHED') {
    throw new RoandActiveReadinessError(
      'exited',
      `roand ${expectation.fullVersion} is recorded active but was never started from its install directory.`
    )
  }
  if (liveness !== 'LIVE') {
    throw new RoandActiveReadinessError(
      'unverifiable',
      `roand ${expectation.fullVersion} process state is unverifiable.`
    )
  }
}

export function activeRoandReadinessFromOutput(
  host: RemoteHostPlatform,
  readinessOutput: string,
  expectation: RoandActivationExpectation
): ServeReadiness {
  return gatedReadiness(
    parseRoandReadinessWaitOutput(host, readinessOutput),
    expectation,
    'The active roand'
  )
}

/** Accept recovery/rollback launches only when they prove the expected build. */
export async function launchRoandSlotAndAwaitReadiness(
  target: RoandRemoteExecTarget & {
    readinessTimeoutMs?: number
    sleep?: (ms: number) => Promise<void>
  },
  spec: RoandLaunchSpec,
  expectation: RoandActivationExpectation
): Promise<ServeReadiness> {
  const parsed = await launchRoandAndAwaitReadiness(target, spec)
  try {
    return gatedReadiness(parsed, expectation, `roand ${spec.fullVersion}`)
  } catch (error) {
    if (!(error instanceof RoandActiveReadinessError)) {
      throw error
    }
    const message = await withRoandLogTail(target, spec.remoteInstallDir, error.message)
    throw new RoandLaunchReadinessError(error.verdict, message)
  }
}
