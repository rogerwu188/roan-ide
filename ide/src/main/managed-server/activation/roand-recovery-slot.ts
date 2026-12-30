/** Only positive host evidence proves slot exit. Unanswered probes stay unverifiable and never authorize starting a second slot. */
import type { ServeReadiness } from '../../server/serve-readiness'
import type { RoandActivationExpectation } from './roand-activation-gate'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'
import { ROAND_INSTALL_MODEL } from '../install/remote-install-model'
import { computeRemoteInstallDir } from '../install/remote-versioned-install'
import { readRemoteRoandBuildHash } from '../install/roand-remote-build-hash'
import {
  launchRoandSlotAndAwaitReadiness,
  RoandActiveReadinessError,
  RoandLaunchReadinessError,
  probeActiveRoandReadiness
} from './roand-active-readiness'
import {
  roandLivenessProbeCommand,
  roandLivenessProvenExited,
  parseRoandLiveness,
  type RoandLiveness
} from '../install/roand-remote-launch'
import {
  parseRoandStopOutcome,
  stopRoandCommand,
  type RoandStopOutcome
} from '../install/roand-remote-process-control'
import {
  execRoandRemote,
  type RoandRemoteExecTarget
} from '../install/roand-remote-runtime-control'
import { roandActivationTransactionRoot } from './roand-activation-transaction'
import { heldDataRootOwnerFromRoandLog } from '../../../shared/remote-runtime/roand-lifecycle/roand-startup-failure'
import {
  initialRoandActivationAdmissionCommand,
  parseInitialRoandActivationAdmission,
  type RoandInitialActivationAdmission
} from './roand-initial-activation-admission'

export const ROAND_SLOT_STOP_WAIT_SECONDS = 20

export type RoandSlotOptions = RoandRemoteExecTarget & {
  remoteHome: string
  /** Host Node for legacy slots only; a slot's own runtime marker wins. */
  nodePath: string
  userDataDir: string
  bindHost: string
  port: number
  readinessTimeoutMs?: number
  sleep?: (ms: number) => Promise<void>
}

export type RoandSlotIdentity = { version: string; remoteDir: string; buildHash: string }

function expectation(identity: RoandSlotIdentity): RoandActivationExpectation {
  return { buildHash: identity.buildHash, fullVersion: identity.version }
}

export function roandSlotDir(options: RoandSlotOptions, version: string): string {
  return computeRemoteInstallDir(ROAND_INSTALL_MODEL, options.remoteHome, version)
}

/** Hash installed bytes so readiness must prove the same build. */
export async function resolveRoandSlotIdentity(
  options: RoandSlotOptions,
  version: string
): Promise<RoandSlotIdentity> {
  const remoteDir = roandSlotDir(options, version)
  return { version, remoteDir, buildHash: await readRemoteRoandBuildHash(options, remoteDir) }
}

export async function launchRoandSlot(
  options: RoandSlotOptions,
  identity: RoandSlotIdentity
): Promise<ServeReadiness> {
  try {
    return await launchRoandSlotAndAwaitReadiness(
      options,
      {
        remoteInstallDir: identity.remoteDir,
        nodePath: options.nodePath,
        fullVersion: identity.version,
        userDataDir: options.userDataDir,
        bindHost: options.bindHost,
        port: options.port,
        // Every SSH launch is client-managed, so every one may idle out and be woken on connect.
        activationRoot: roandActivationTransactionRoot(options.host, options.remoteHome)
      },
      expectation(identity)
    )
  } catch (error) {
    throw await withHeldDataRootCode(options, identity, error)
  }
}

/** Proves the slot serves, starting it only on proven exit. */
export async function ensureRoandSlotServing(
  options: RoandSlotOptions,
  identity: RoandSlotIdentity
): Promise<ServeReadiness> {
  const liveness = parseRoandLiveness(
    await execRoandRemote(options, roandLivenessProbeCommand(options.host, identity.remoteDir))
  )
  if (liveness === 'LIVE') {
    return probeActiveRoandReadiness(
      { ...options, remoteInstallDir: identity.remoteDir },
      expectation(identity)
    )
  }
  if (!roandLivenessProvenExited(liveness)) {
    throw new RoandActiveReadinessError(
      'unverifiable',
      `roand ${identity.version} process state is unverifiable.`
    )
  }
  return await launchRoandSlot(options, identity)
}

/** roand refused the data root to a live owner that still holds it, so retrying cannot succeed. Usually one this app didn't start; an orphan of ours is stopped the same way. */
async function withHeldDataRootCode(
  options: RoandSlotOptions,
  identity: RoandSlotIdentity,
  error: unknown
): Promise<unknown> {
  if (!(error instanceof RoandLaunchReadinessError)) {
    return error
  }
  const owner = heldDataRootOwnerFromRoandLog(error.message)
  if (!owner) {
    return error
  }
  try {
    // roand.log is append-only, so the refusal may predate this launch; the owner it named must still be live
    // with the same start timestamp so a recycled decimal PID cannot be misattributed.
    const admission = await dataRootOwnerAdmission(options, identity.remoteDir)
    if (admission.decision !== 'defer' || admission.livePid !== owner.pid) {
      return error
    }
    if (owner.startedAt !== null && admission.liveStartedAt !== owner.startedAt) {
      return error
    }
    return new RoandLaunchReadinessError(error.verdict, error.message, admission.code)
  } catch {
    return error
  }
}

/** `justLaunched` only for a slot this run started; otherwise the readiness PID must agree. */
export async function stopRoandSlot(
  options: RoandSlotOptions,
  remoteDir: string,
  justLaunched: boolean
): Promise<RoandStopOutcome> {
  return parseRoandStopOutcome(
    await execRoandRemote(
      options,
      stopRoandCommand(
        options.host,
        remoteDir,
        justLaunched
          ? { waitSeconds: ROAND_SLOT_STOP_WAIT_SECONDS, justLaunched: true }
          : { waitSeconds: ROAND_SLOT_STOP_WAIT_SECONDS, nodePath: options.nodePath }
      )
    )
  )
}

type RoandSlotQuiescence = 'exited' | 'other-slot-serving'

/** Prove candidate exit before replacing state and rule out another running slot, unless it already serves. Missing PID files prove nothing: SSH may drop after nohup but before $! is recorded, so inspect data-root ownership. */
export async function quiesceInterruptedRoandSlot(
  options: RoandSlotOptions,
  /** `null` when nothing was launched, so only `otherSlot` needs ruling out. */
  version: string | null,
  otherSlot: RoandSlotIdentity | null
): Promise<RoandSlotQuiescence> {
  const remoteDir = version === null ? null : roandSlotDir(options, version)
  const stopped =
    remoteDir === null ? 'already-exited' : await stopRoandSlot(options, remoteDir, false)
  let exited = stopped === 'stopped' || stopped === 'already-exited'
  if ((stopped === 'unknown' || stopped === 'unconfirmed') && remoteDir !== null) {
    // No verified answer, e.g. the slot died before readiness; liveness decides.
    exited = roandLivenessProvenExited(await slotLiveness(options, remoteDir))
  }
  if (otherSlot) {
    const other = await slotLiveness(options, otherSlot.remoteDir)
    if (other === 'LIVE' && (exited || stopped === 'no-pid')) {
      // The serving slot holds the instance lock, so a PID-less launch cannot own the state.
      await probeActiveRoandReadiness(
        { ...options, remoteInstallDir: otherSlot.remoteDir },
        expectation(otherSlot)
      )
      return 'other-slot-serving'
    }
    if (!roandLivenessProvenExited(other)) {
      throw new RoandActiveReadinessError(
        'unverifiable',
        `roand ${version ?? 'candidate'} (${stopped}) and ${otherSlot.version} (${other}) cannot both be ` +
          'ruled out as owners of the shared state; it was not replaced.'
      )
    }
  }
  if (!exited && stopped === 'no-pid' && remoteDir !== null) {
    exited = (await dataRootOwnerAdmission(options, remoteDir)).decision === 'proceed'
  }
  if (!exited) {
    throw new RoandActiveReadinessError(
      'unverifiable',
      `roand ${version ?? 'candidate'} could not be confirmed stopped (${stopped}); replacing its state would be unsafe.`
    )
  }
  return 'exited'
}

export async function dataRootOwnerAdmission(
  options: RoandSlotOptions,
  remoteDir: string
): Promise<RoandInitialActivationAdmission> {
  return parseInitialRoandActivationAdmission(
    await execRoandRemote(
      options,
      initialRoandActivationAdmissionCommand(
        options.host,
        options.userDataDir,
        remoteDir,
        options.nodePath
      )
    )
  )
}

/** A dead `.roand-pid` can name an older launcher's shell; the data-root owner records must be clear too. */
export async function slotProvenStopped(
  options: RoandSlotOptions,
  remoteDir: string,
  /** Slots whose runtime may read the owner records when this slot's own runtime is what broke. */
  fallbackRuntimeDirs: readonly string[] = []
): Promise<boolean> {
  if (!roandLivenessProvenExited(await slotLiveness(options, remoteDir))) {
    return false
  }
  for (const dir of [remoteDir, ...fallbackRuntimeDirs]) {
    const output = await execRoandRemote(
      options,
      initialRoandActivationAdmissionCommand(
        options.host,
        options.userDataDir,
        dir,
        options.nodePath
      )
    ).catch((error: unknown) => {
      // A runtime that exits non-zero answered nothing; a dropped SSH command proves nothing either way.
      if (isUnconfirmedSshCommandTermination(error)) {
        throw error
      }
      return ''
    })
    // Any runtime reads the same owner records; only a silent one (it could not start) tries the next.
    if (/^(CLEAR|LIVE |UNVERIFIABLE )/mu.test(output)) {
      return parseInitialRoandActivationAdmission(output).decision === 'proceed'
    }
  }
  return false
}

export async function slotLiveness(
  options: RoandSlotOptions,
  remoteDir: string
): Promise<RoandLiveness> {
  return parseRoandLiveness(
    await execRoandRemote(options, roandLivenessProbeCommand(options.host, remoteDir))
  )
}
