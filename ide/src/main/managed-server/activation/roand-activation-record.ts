// Keep activation identity, rollback target and state snapshot outside version directories so GC cannot erase recovery metadata.
import {
  remoteInstallDirName,
  remoteInstallVersionDirRegex,
  ROAND_INSTALL_MODEL
} from '../install/remote-install-model'

export const ROAND_ACTIVATION_FILENAME = 'roand-active.json'
export const ROAND_ACTIVATION_SCHEMA_VERSION = 1

export const ROAND_STATE_SNAPSHOT_DIR = 'roand-state-snapshots'

export type RoandStateSnapshot = {
  dirName: string
  /** Activation this snapshot precedes. */
  takenBeforeVersion: string
  /** Build that produced this state and can read it during rollback. */
  readableByVersion: string | null
  takenAt: string
}

export type RoandActivationRecord = {
  schemaVersion: typeof ROAND_ACTIVATION_SCHEMA_VERSION
  /** Content-hashed install version; null before activation or after decommission. */
  active: string | null
  /** Rollback target, pinned against GC. */
  previous: string | null
  activatedAt: string | null
  snapshot: RoandStateSnapshot | null
  /** Optional app provenance; older builds omit it, so mixed-version readers must tolerate absence. */
  activeAppVersion?: string
  previousAppVersion?: string
  /** Explicit rollback suppresses reconnect auto-reactivation of this build. */
  rolledBackFrom?: string
  /** The base tarball a first standalone cutover replaced; `previous` is null for it. */
  previousBase?: RoandBaseIdentity
}

export type RoandBaseIdentity = { roandVersion: string; buildHash: string }

export function emptyRoandActivationRecord(): RoandActivationRecord {
  return {
    schemaVersion: ROAND_ACTIVATION_SCHEMA_VERSION,
    active: null,
    previous: null,
    activatedAt: null,
    snapshot: null
  }
}

/** Distinguish absent from unreadable so older clients cannot deploy over records they cannot interpret. */
export type RoandActivationReadResult =
  | { state: 'absent' }
  | { state: 'ok'; record: RoandActivationRecord }
  | { state: 'unreadable'; reason: string }

export function parseRoandActivationRecord(raw: string | null): RoandActivationReadResult {
  if (raw === null || raw.trim() === '') {
    return { state: 'absent' }
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch (error) {
    return {
      state: 'unreadable',
      reason: `activation record is not JSON: ${error instanceof Error ? error.message : String(error)}`
    }
  }
  if (typeof parsed !== 'object' || parsed === null) {
    return { state: 'unreadable', reason: 'activation record is not an object' }
  }
  const record = parsed as Partial<RoandActivationRecord>
  if (record.schemaVersion !== ROAND_ACTIVATION_SCHEMA_VERSION) {
    return {
      state: 'unreadable',
      reason:
        `activation record schemaVersion ${String(record.schemaVersion)} is not ` +
        `${ROAND_ACTIVATION_SCHEMA_VERSION}; this client cannot safely interpret it`
    }
  }
  return {
    state: 'ok',
    record: {
      schemaVersion: ROAND_ACTIVATION_SCHEMA_VERSION,
      active: typeof record.active === 'string' ? record.active : null,
      previous: typeof record.previous === 'string' ? record.previous : null,
      activatedAt: typeof record.activatedAt === 'string' ? record.activatedAt : null,
      snapshot: parseSnapshot(record.snapshot),
      ...(typeof record.activeAppVersion === 'string'
        ? { activeAppVersion: record.activeAppVersion }
        : {}),
      ...(typeof record.previousAppVersion === 'string'
        ? { previousAppVersion: record.previousAppVersion }
        : {}),
      ...(typeof record.rolledBackFrom === 'string'
        ? { rolledBackFrom: record.rolledBackFrom }
        : {}),
      ...parsePreviousBase(record.previousBase)
    }
  }
}

function parsePreviousBase(value: unknown): Pick<RoandActivationRecord, 'previousBase'> {
  if (typeof value !== 'object' || value === null) {
    return {}
  }
  const { roandVersion, buildHash }: Partial<Record<keyof RoandBaseIdentity, unknown>> = value
  return typeof roandVersion === 'string' && typeof buildHash === 'string'
    ? { previousBase: { roandVersion, buildHash } }
    : {}
}

/** Boot reads the record strictly: a blank file or an `active` that is neither a version nor null is damage, never "nothing active". */
export function parseRoandActivationRecordStrict(raw: string): RoandActivationReadResult {
  if (raw.trim() === '') {
    return { state: 'unreadable', reason: 'activation record is empty' }
  }
  const parsed = parseRoandActivationRecord(raw)
  if (parsed.state !== 'ok') {
    return parsed
  }
  const written: { active?: unknown } = JSON.parse(raw)
  const { active } = written
  return active === null ||
    (typeof active === 'string' &&
      remoteInstallVersionDirRegex(ROAND_INSTALL_MODEL).test(
        remoteInstallDirName(ROAND_INSTALL_MODEL, active)
      ))
    ? parsed
    : { state: 'unreadable', reason: 'activation record `active` is neither a version nor null' }
}

function parseSnapshot(value: unknown): RoandStateSnapshot | null {
  if (typeof value !== 'object' || value === null) {
    return null
  }
  const snapshot = value as Partial<RoandStateSnapshot>
  if (typeof snapshot.dirName !== 'string' || typeof snapshot.takenBeforeVersion !== 'string') {
    return null
  }
  return {
    dirName: snapshot.dirName,
    takenBeforeVersion: snapshot.takenBeforeVersion,
    readableByVersion:
      typeof snapshot.readableByVersion === 'string' ? snapshot.readableByVersion : null,
    takenAt: typeof snapshot.takenAt === 'string' ? snapshot.takenAt : ''
  }
}

/** Omit advisory fields dropped by older peers so their journals still match the committed core record. */
export function coreRoandActivationRecord(record: RoandActivationRecord): RoandActivationRecord {
  const {
    activeAppVersion: _app,
    previousAppVersion: _prev,
    rolledBackFrom: _held,
    previousBase: _base,
    ...core
  } = record
  return core
}

export function serializeRoandActivationRecord(record: RoandActivationRecord): string {
  return `${JSON.stringify(record, null, 2)}\n`
}

export function withActivatedVersion(
  record: RoandActivationRecord,
  version: string,
  snapshot: RoandStateSnapshot | null,
  now: Date,
  appVersion?: string,
  /** Standalone first cutover only: the base tarball this activation replaces. */
  replacedBase?: RoandBaseIdentity
): RoandActivationRecord {
  const same = record.active === version
  const previousBase = same ? record.previousBase : replacedBase
  // A decommissioned record can retain app provenance without naming an active predecessor.
  const previousAppVersion = same
    ? record.previousAppVersion
    : record.active
      ? record.activeAppVersion
      : undefined
  return {
    schemaVersion: ROAND_ACTIVATION_SCHEMA_VERSION,
    active: version,
    // Re-activating identical bytes must preserve the existing rollback target.
    previous: same ? record.previous : record.active,
    activatedAt: now.toISOString(),
    snapshot: same ? record.snapshot : snapshot,
    ...(appVersion ? { activeAppVersion: appVersion } : {}),
    ...(previousAppVersion ? { previousAppVersion } : {}),
    ...(previousBase ? { previousBase } : {})
  }
}

export function withRolledBackVersion(
  record: RoandActivationRecord,
  now: Date
): RoandActivationRecord {
  return {
    schemaVersion: ROAND_ACTIVATION_SCHEMA_VERSION,
    active: record.previous,
    // Rolling back must not offer the failed build as the next rollback target.
    previous: null,
    activatedAt: now.toISOString(),
    // Restoring consumes the snapshot taken before the outgoing build ran.
    snapshot: null,
    ...(record.previousAppVersion ? { activeAppVersion: record.previousAppVersion } : {}),
    ...(record.active ? { rolledBackFrom: record.active } : {})
  }
}

export function withDeactivatedVersion(record: RoandActivationRecord): RoandActivationRecord {
  return {
    schemaVersion: ROAND_ACTIVATION_SCHEMA_VERSION,
    active: null,
    // Pin the stopped build for redeploy and any daemon still using its entry.
    previous: record.active,
    activatedAt: null,
    snapshot: null
  }
}

/** Commit-only provenance; never journal it because released peers compare core-only stop records byte for byte. */
export function withDeactivatedVersionCommitted(
  record: RoandActivationRecord
): RoandActivationRecord {
  return {
    ...withDeactivatedVersion(record),
    // Newer state may survive decommission; preserve provenance so older planners still refuse it.
    ...(record.activeAppVersion ? { activeAppVersion: record.activeAppVersion } : {}),
    ...(record.rolledBackFrom ? { rolledBackFrom: record.rolledBackFrom } : {})
  }
}

/** Pin rollback bytes and any outgoing bundle still serving a live daemon. */
export function roandGcPinnedDirNames(
  record: RoandActivationRecord,
  daemonEntryVersion?: string | null
): string[] {
  return roandInstallDirNames([record.active, record.previous, daemonEntryVersion])
}

export function roandInstallDirNames(versions: readonly (string | null | undefined)[]): string[] {
  const named = versions.filter((v): v is string => typeof v === 'string' && v.length > 0)
  return [...new Set(named)].map((version) => remoteInstallDirName(ROAND_INSTALL_MODEL, version))
}
