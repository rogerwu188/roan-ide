import {
  isRetainedRoandMigrationSourceCutover,
  type RoandMigrationSourceCutover
} from '../../../shared/roand-migration/roand-migration-source-cutover'
import {
  getRoandSshDeployment,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { listRoandMigrationSourceCutovers } from '../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'

type RoandManagedPendingMigration = {
  migrationId: string
  environmentId: string
  name: string
  sshTargetId: string
  phase: RoandMigrationSourceCutover['phase']
  startedAt: string
}

/** Unreadable journals must not look like absent migrations. */
export function listPendingManagedRoandMigrations(
  userDataPath: string
): RoandManagedPendingMigration[] {
  return (
    listRoandMigrationSourceCutovers(userDataPath)
      // Committed/retained journals preserve downgrade recovery, not pending migration work.
      .filter(
        (cutover) =>
          cutover.phase !== 'source-retired' && !isRetainedRoandMigrationSourceCutover(cutover)
      )
      .map((cutover) => ({
        migrationId: cutover.migrationId,
        environmentId: cutover.destinationEnvironmentId,
        name: cutover.destinationName,
        sshTargetId: cutover.sshTargetId,
        phase: cutover.phase,
        startedAt: cutover.startedAt
      }))
  )
}

export function findIncompleteManagedRoandMigration(
  userDataPath: string,
  environmentId: string
): RoandManagedPendingMigration | null {
  return (
    listPendingManagedRoandMigrations(userDataPath).find(
      (migration) => migration.environmentId === environmentId
    ) ?? null
  )
}

export function environmentMatchesManagedRoandCutover(
  environment: KnownRuntimeEnvironment,
  cutover: RoandMigrationSourceCutover
): boolean {
  const deployment = getRoandSshDeployment(environment)
  return (
    environment.id === cutover.destinationEnvironmentId &&
    environment.name === cutover.destinationName &&
    deployment?.sshTargetId === cutover.sshTargetId &&
    deployment.sshTargetGeneration === cutover.sshTargetGeneration
  )
}
