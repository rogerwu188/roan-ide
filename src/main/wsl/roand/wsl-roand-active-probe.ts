/**
 * WSL reads an active slot's liveness, readiness and pid in one guest command; SSH keeps
 * `probeActiveRoandReadiness`'s separate reads. The answers are judged exactly as those are.
 */
import type { RoandHostTarget } from '../../managed-server/install/roand-host-transport'
import type { RoandRemoteContext } from '../../managed-server/install/roand-remote-context'
import { roandLivenessProbeCommand } from '../../managed-server/install/roand-remote-launch'
import { readRoandReadinessNowCommand } from '../../managed-server/install/roand-remote-readiness-wait'
import { execRoandRemote } from '../../managed-server/install/roand-remote-runtime-control'
import { ROAND_PID_FILENAME } from '../../managed-server/install/roand-remote-host-support'
import { managedRoandInstallDir } from '../../managed-server/lifecycle/roand-managed-runtime-context'
import {
  activeRoandReadinessFromOutput,
  assertActiveRoandLive,
  RoandActiveReadinessError
} from '../../managed-server/activation/roand-active-readiness'
import { computeLocalRoandBuildHash } from '../../managed-server/install/roand-local-build-hash'
import type { ServeReadiness } from '../../server/serve-readiness'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { ROAND_WSL_HOST_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'
import { execCommand } from '../../ssh/remote-exec/remote-exec-command'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'

const SECTION_END = '__ROAN_WSL_ACTIVE_PROBE_END__'
const WSL_HOST_LAUNCH = '__ROAN_WSL_HOST_LAUNCH__'
const OTHER_LAUNCH = '__ROAN_OTHER_LAUNCH__'

/**
 * How the serving roand was started: by a WSL host (it carries the marker), some other way
 * (usually an SSH host pointed at the distro, #43632), or unknown when its environment is unreadable.
 */
export type WslRoandLaunchMode = 'wsl-host' | 'other' | 'unknown'

type WslContext = RoandRemoteContext<RoandHostTarget>

function pidFile(context: WslContext, fullVersion: string): string {
  return quotePosixShell(
    joinRemotePath(context.host, managedRoandInstallDir(context, fullVersion), ROAND_PID_FILENAME)
  )
}

function pidCommand(context: WslContext, fullVersion: string): string {
  return `cat ${pidFile(context, fullVersion)} 2>/dev/null || true`
}

/**
 * The readiness file says nothing of the launch, so read the process's own environment. An
 * unreadable or empty one (another user's process, a kernel thread) prints nothing: unknown.
 */
function launchModeCommand(context: WslContext, fullVersion: string): string {
  return (
    `roand_lp=$(cat ${pidFile(context, fullVersion)} 2>/dev/null); case "$roand_lp" in "" | *[!0-9]*) ;; ` +
    `*) roand_le=$(tr '\\0' '\\n' 2>/dev/null < "/proc/$roand_lp/environ"); ` +
    `if [ -n "$roand_le" ]; then if printf '%s\\n' "$roand_le" | ` +
    `grep -qx ${quotePosixShell(`${ROAND_WSL_HOST_ENV}=1`)}; then echo ${WSL_HOST_LAUNCH}; ` +
    `else echo ${OTHER_LAUNCH}; fi; fi;; esac`
  )
}

function parseLaunchMode(output: string): WslRoandLaunchMode {
  // A pid file without its newline runs the pid and the answer together.
  return output.includes(WSL_HOST_LAUNCH)
    ? 'wsl-host'
    : output.includes(OTHER_LAUNCH)
      ? 'other'
      : 'unknown'
}

function parsePid(output: string): number | null {
  const pid = Number.parseInt(output, 10)
  return Number.isSafeInteger(pid) && pid > 0 ? pid : null
}

export async function readWslRoandPid(
  context: WslContext,
  fullVersion: string,
  signal?: AbortSignal
): Promise<number | null> {
  return parsePid(
    await execCommand(context.connection, pidCommand(context, fullVersion), { signal })
  )
}

/** Each section ends with a marker on its own line; the newline before it is the probe's own. */
export function wslRoandActiveProbeCommand(context: WslContext, fullVersion: string): string {
  const installDir = managedRoandInstallDir(context, fullVersion)
  const end = `printf '\\n%s\\n' ${SECTION_END}`
  return [
    roandLivenessProbeCommand(context.host, installDir),
    end,
    readRoandReadinessNowCommand(context.host, installDir),
    end,
    pidCommand(context, fullVersion),
    // Same section as the pid: parsePid reads only its first number.
    launchModeCommand(context, fullVersion)
  ].join('\n')
}

export async function probeWslActiveRoand(
  context: WslContext,
  localRoandDir: string,
  fullVersion: string,
  signal?: AbortSignal
): Promise<{ readiness: ServeReadiness; pid: number | null; launch: WslRoandLaunchMode }> {
  const output = await execRoandRemote(
    { conn: context.connection, host: context.host, signal },
    wslRoandActiveProbeCommand(context, fullVersion)
  )
  const sections = output.split(`\n${SECTION_END}\n`)
  if (sections.length !== 3) {
    throw new RoandActiveReadinessError(
      'unverifiable',
      `roand ${fullVersion} process state is unverifiable.`
    )
  }
  const [liveness = '', readiness = '', pid = ''] = sections
  const expectation = { buildHash: computeLocalRoandBuildHash(localRoandDir), fullVersion }
  assertActiveRoandLive(liveness, expectation)
  return {
    readiness: activeRoandReadinessFromOutput(context.host, readiness, expectation),
    pid: parsePid(pid),
    launch: parseLaunchMode(pid)
  }
}
