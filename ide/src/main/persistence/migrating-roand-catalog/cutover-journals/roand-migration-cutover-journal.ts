/** Persist journals in owner-only profile sidecars: older profile schemas drop unknown fields but retain fences, so an in-profile journal could vanish on downgrade. Unreadable journals fail closed. */
import {
  MAX_ROAND_MIGRATION_SOURCE_CUTOVERS,
  isRetainedRoandMigrationSourceCutover,
  parseRoandMigrationSourceCutover,
  type RoandMigrationSourceCutover
} from '../../../../shared/roand-migration/roand-migration-source-cutover'
import {
  createMigrationJournalDirectory,
  orderMigrationJournalChain
} from './migration-journal-directory'

class RoandMigrationCutoverJournalUnreadableError extends Error {
  constructor(detail: string) {
    super(`The migration journal cannot be read, so the SSH host stays fenced: ${detail}`)
    this.name = 'RoandMigrationCutoverJournalUnreadableError'
  }
}

type JournalChangeListener = (userDataPath: string) => void
let journalChangeListener: JournalChangeListener | null = null

export function setRoandMigrationJournalChangeListener(
  listener: JournalChangeListener | null
): void {
  journalChangeListener = listener
}

const journals = createMigrationJournalDirectory({
  directoryName: 'roand-migration-cutovers',
  // A manifest carries catalog rows and dormant session state, never scrollback bytes.
  maxFileBytes: 16 * 1024 * 1024,
  parse: parseRoandMigrationSourceCutover,
  unreadable: (detail) => new RoandMigrationCutoverJournalUnreadableError(detail),
  onChange: (userDataPath) => journalChangeListener?.(userDataPath)
})

export function roandMigrationCutoverJournalDirectory(userDataPath: string): string {
  return journals.directory(userDataPath)
}

/** Never skip an unreadable or untrusted journal. */
export function listRoandMigrationSourceCutovers(
  userDataPath: string
): RoandMigrationSourceCutover[] {
  return journals.list(userDataPath)
}

export function findRoandMigrationSourceCutoverForTarget(
  userDataPath: string,
  sshTargetId: string
): RoandMigrationSourceCutover | null {
  const chain = listRoandMigrationCutoverChainForTarget(userDataPath, sshTargetId)
  return chain.at(-1) ?? null
}

/** Oldest first; throws unless the target's journals form one chain of delta moves. */
export function listRoandMigrationCutoverChainForTarget(
  userDataPath: string,
  sshTargetId: string
): RoandMigrationSourceCutover[] {
  const matches = listRoandMigrationSourceCutovers(userDataPath).filter(
    (cutover) => cutover.sshTargetId === sshTargetId
  )
  return orderMigrationJournalChain(
    matches,
    (detail) => new RoandMigrationCutoverJournalUnreadableError(detail),
    `SSH target ${sshTargetId}`
  )
}

/** Flush before returning so later fence writes always have a durable journal. */
export function writeRoandMigrationSourceCutover(
  userDataPath: string,
  cutover: RoandMigrationSourceCutover
): void {
  const parsed = parseRoandMigrationSourceCutover(cutover)
  const existing = listRoandMigrationSourceCutovers(userDataPath)
  // Finished retained cutovers can wait two releases; only in-flight journals count toward the bound.
  const inFlight = existing.filter(
    (entry) => entry.phase !== 'source-retired' && !isRetainedRoandMigrationSourceCutover(entry)
  )
  if (
    !existing.some((entry) => entry.migrationId === parsed.migrationId) &&
    inFlight.length >= MAX_ROAND_MIGRATION_SOURCE_CUTOVERS
  ) {
    throw new Error('roand_migration_cutover_capacity_exceeded')
  }
  journals.write(userDataPath, parsed)
}

export function removeRoandMigrationSourceCutover(userDataPath: string, migrationId: string): void {
  journals.remove(userDataPath, migrationId)
}

export function removeRoandMigrationJournalsForDestination(
  userDataPath: string,
  sshTargetId: string,
  environmentId: string
): void {
  for (const cutover of listRoandMigrationSourceCutovers(userDataPath)) {
    if (cutover.sshTargetId === sshTargetId && cutover.destinationEnvironmentId === environmentId) {
      removeRoandMigrationSourceCutover(userDataPath, cutover.migrationId)
    }
  }
}
