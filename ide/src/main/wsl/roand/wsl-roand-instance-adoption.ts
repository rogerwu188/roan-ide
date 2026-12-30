/** Adopt serving unrecorded roand under the activation fence only when lock, readiness and installed build identify the same process. Never kill it without census; launching another loses the instance lock. Normal update admission handles version changes. */
import { ROAND_LOCK_FILE_NAME } from '../../roand/instance-lock/roand-instance-lock'
import {
  parseRoandInstanceLockRecord,
  type RoandLockRecord
} from '../../roand/instance-lock/roand-instance-lock-record'
import { compareRoandProcessIdentity } from '../../roand/instance-lock/roand-process-start-time'
import type { RoandActivationRecord } from '../../managed-server/activation/roand-activation-record'
import {
  readRoandActivationRecord,
  writeRoandActivationRecord
} from '../../managed-server/activation/roand-activation-record-store'
import { evaluateRoandActivation } from '../../managed-server/activation/roand-activation-gate'
import { withRoandActivationLock } from '../../managed-server/activation/roand-activation-lock'
import { sameRoandActivationRecord } from '../../managed-server/activation/roand-activation-transaction'
import { readRoandActivationTransaction } from '../../managed-server/activation/roand-activation-transaction-store'
import { readRemoteRoandManagedStopTarget } from '../../managed-server/lifecycle/roand-managed-remote-stop'
import {
  roandSlotDir,
  resolveRoandSlotIdentity,
  type RoandSlotOptions
} from '../../managed-server/activation/roand-recovery-slot'
import { ROAND_PID_FILENAME } from '../../managed-server/install/roand-remote-host-support'
import {
  parseRoandReadinessWaitOutput,
  readRoandReadinessNowCommand
} from '../../managed-server/install/roand-remote-readiness-wait'
import { readBoundedRoandRemoteRecord } from '../../managed-server/install/roand-remote-record-file'
import { execRoandRemote } from '../../managed-server/install/roand-remote-runtime-control'
import {
  ROAND_INSTALL_MODEL,
  remoteInstallDirName,
  remoteInstallVersionDirRegex
} from '../../managed-server/install/remote-install-model'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import {
  readWslGuestIdentity,
  wslGuestRoandIncarnation,
  type WslGuestIdentity
} from '../execution/wsl-guest-process-identity'
import type { WslRoandInstanceLockRead } from './wsl-roand-connect-state-snapshot'

const LOCK_RECORD_MAX_BYTES = 64 * 1024
const UNRECORDED_ROAND_CODE = 'wsl_roand_unrecorded_instance_unverifiable'

export type WslRoandAdoption =
  | { outcome: 'none' }
  | { outcome: 'adopted'; version: string; pid: number; record: RoandActivationRecord }

export class WslRoandUnrecordedInstanceError extends Error {
  readonly code = UNRECORDED_ROAND_CODE
  constructor(message: string) {
    super(message)
    this.name = 'WslRoandUnrecordedInstanceError'
  }
}

type LockHolder = { pid: number; version: string }

async function readLiveLockHolder(
  slot: RoandSlotOptions,
  preRead?: WslRoandInstanceLockRead
): Promise<LockHolder | null> {
  const lockPath = joinRemotePath(slot.host, slot.userDataDir, ROAND_LOCK_FILE_NAME)
  const read =
    preRead ?? (await readBoundedRoandRemoteRecord(slot, lockPath, LOCK_RECORD_MAX_BYTES))
  const lock = read.state === 'present' ? parseRoandInstanceLockRecord(read.raw) : null
  // Desktop-role or malformed locks identify no roand to adopt.
  if (!lock || lock.role === 'desktop') {
    return null
  }
  // Adopt only proven-live holders; otherwise let the host's instance lock arbitrate launch.
  // The snapshot's identity counts only if it was read for this same pid.
  const known =
    preRead?.state === 'present' && preRead.holder?.pid === lock.pid ? preRead.holder.guest : null
  return (await lockHolderLiveness(slot, lock, known)) === 'live'
    ? { pid: lock.pid, version: lock.version }
    : null
}

type LockHolderLiveness = 'live' | 'unverifiable' | 'exited'

/** A PID is no identity after a distro restart reuses it: the lock's boot id and start ticks are. */
async function lockHolderLiveness(
  slot: RoandSlotOptions,
  lock: RoandLockRecord,
  known: WslGuestIdentity | null = null
): Promise<LockHolderLiveness> {
  const guest = known ?? (await readWslGuestIdentity(slot.conn, lock.pid))
  if (!guest) {
    return 'unverifiable'
  }
  const incarnation = wslGuestRoandIncarnation(guest)
  // The guest answered, and no process has that PID.
  if (!incarnation) {
    return 'exited'
  }
  // Compare boot IDs case-insensitively because readers normalize them.
  const recorded = lock.bootId ? { ...lock, bootId: lock.bootId.toLowerCase() } : lock
  const verdict = compareRoandProcessIdentity(lock.pid, recorded, {
    incarnation: () => incarnation,
    // Ignore wall-clock starts: guest clocks jump after host sleep.
    startedAtMs: () => null,
    platform: 'linux'
  })
  return verdict === 'matches' ? 'live' : verdict === 'differs' ? 'exited' : 'unverifiable'
}

async function readSlotPid(slot: RoandSlotOptions, version: string): Promise<number | null> {
  const pidFile = joinRemotePath(slot.host, roandSlotDir(slot, version), ROAND_PID_FILENAME)
  const raw = await execRoandRemote(slot, `cat ${quotePosixShell(pidFile)} 2>/dev/null || true`)
  const pid = Number.parseInt(raw.trim(), 10)
  return Number.isSafeInteger(pid) && pid > 0 ? pid : null
}

/** The holder's slot must publish readiness for this pid, from the build installed there. */
async function proveHolderServesItsSlot(slot: RoandSlotOptions, holder: LockHolder): Promise<void> {
  const label = `An roand (pid ${holder.pid}, ${holder.version}) is running in this distro but is not the recorded one`
  const dirName = remoteInstallDirName(ROAND_INSTALL_MODEL, holder.version)
  if (!remoteInstallVersionDirRegex(ROAND_INSTALL_MODEL).test(dirName)) {
    throw new WslRoandUnrecordedInstanceError(`${label}, and its version is not a slot name.`)
  }
  const target = await readRemoteRoandManagedStopTarget(slot, holder.version)
  if (target.state !== 'ready' || target.context.instance.pid !== holder.pid) {
    throw new WslRoandUnrecordedInstanceError(
      `${label}, and it cannot be identified: ${target.state === 'refused' ? target.reason : 'its readiness names another process.'}`
    )
  }
  const identity = await resolveRoandSlotIdentity(slot, holder.version)
  const readiness = parseRoandReadinessWaitOutput(
    slot.host,
    await execRoandRemote(slot, readRoandReadinessNowCommand(slot.host, identity.remoteDir))
  )
  const verdict = evaluateRoandActivation(
    readiness.state === 'ready' ? readiness.readiness : null,
    {
      buildHash: identity.buildHash,
      fullVersion: identity.version
    }
  )
  if (verdict.decision === 'reject') {
    throw new WslRoandUnrecordedInstanceError(`${label}, and ${verdict.reason}`)
  }
}

function adoptedRecord(
  record: RoandActivationRecord,
  version: string,
  now: Date
): RoandActivationRecord {
  if (record.active === version) {
    return record
  }
  const { activeAppVersion, previousAppVersion: _previousAppVersion, ...rest } = record
  return {
    ...rest,
    active: version,
    previous: record.active ?? record.previous,
    ...(record.active && activeAppVersion ? { previousAppVersion: activeAppVersion } : {}),
    activatedAt: now.toISOString(),
    // Prelaunch snapshot belongs to another activation; rollback must not restore it.
    snapshot: null
  }
}

/** Adopt lock owners missing from record/pid file only with proof; otherwise refuse rather than launch into an occupied instance lock. */
export async function adoptUnrecordedWslRoand(
  slot: RoandSlotOptions,
  record: RoandActivationRecord,
  now: () => Date = () => new Date(),
  /** This connect's snapshot of the lock; the fenced re-check below always reads the host. */
  preReadLock?: WslRoandInstanceLockRead
): Promise<WslRoandAdoption> {
  const holder = await readLiveLockHolder(slot, preReadLock)
  if (!holder) {
    return { outcome: 'none' }
  }
  if (
    record.active === holder.version &&
    (await readSlotPid(slot, holder.version)) === holder.pid
  ) {
    return { outcome: 'none' }
  }
  await proveHolderServesItsSlot(slot, holder)
  return withRoandActivationLock(
    slot,
    async () => {
      const current = await readRoandActivationRecord(slot)
      if (!sameRoandActivationRecord(current, record)) {
        throw new WslRoandUnrecordedInstanceError(
          'The activation record changed while an unrecorded roand was being adopted. Retry.'
        )
      }
      if (await readRoandActivationTransaction(slot)) {
        throw new WslRoandUnrecordedInstanceError(
          'An interrupted activation is pending, so an unrecorded roand cannot be adopted yet.'
        )
      }
      const again = await readLiveLockHolder(slot)
      if (again?.pid !== holder.pid || again.version !== holder.version) {
        throw new WslRoandUnrecordedInstanceError(
          'The unrecorded roand changed while it was being adopted. Retry.'
        )
      }
      const pidFile = joinRemotePath(
        slot.host,
        roandSlotDir(slot, holder.version),
        ROAND_PID_FILENAME
      )
      await execRoandRemote(
        slot,
        `(umask 077 && printf '%s\\n' ${String(holder.pid)} > ${quotePosixShell(pidFile)})`
      )
      const next = adoptedRecord(current, holder.version, now())
      if (next !== current) {
        await writeRoandActivationRecord(slot, next)
      }
      return {
        outcome: 'adopted' as const,
        version: holder.version,
        pid: holder.pid,
        record: next
      }
    },
    () => {
      throw new WslRoandUnrecordedInstanceError(
        'Another ROAN IDE is changing this distro’s server, so an unrecorded roand cannot be adopted now.'
      )
    }
  )
}
