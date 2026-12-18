// In-place WSL moves require the desktop-launched roand in the source distro to own the unchanged paths.
import type { RoandMigrationManifestSource } from '../../../shared/roand-migration/roand-migration-manifest'
import { isRoandMigrationLocalWslSource } from '../../../shared/roand-migration/roand-migration-source-kind'
import { isWslHostRoandProcess } from '../../wsl/filesystem/wsl-guest-windows-drive-path'
import { ROAND_WSL_DISTRO_GUID_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-server-launch-env'

export const ROAND_MIGRATION_SOURCE_NOT_THIS_HOST = 'roand_migration_source_not_this_host'

export function servesLocalWslMigrationSource(
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform
): boolean {
  return isWslHostRoandProcess(env, platform)
}

// E2E hosts stand in for a WSL host's roand; a real one is identified by isWslHostRoandProcess.
export const ROAN_E2E_WSL_MOVE_DESTINATION_ENV = 'ROAN_E2E_WSL_MOVE_DESTINATION'

/**
 * Whether this host is a WSL move's destination: it installs moved panes' terminal history and
 * serves their stored scrollback. Every other host keeps that wire surface off.
 */
export function servesWslMovedPaneHistory(env: NodeJS.ProcessEnv = process.env): boolean {
  return isWslHostRoandProcess(env) || env[ROAN_E2E_WSL_MOVE_DESTINATION_ENV] === '1'
}

export function assertRoandMigrationSourceServedHere(
  source: RoandMigrationManifestSource,
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform
): void {
  if (!isRoandMigrationLocalWslSource(source)) {
    return
  }
  // WSL distro names and their UNC forms are case-insensitive.
  const distro = env.WSL_DISTRO_NAME?.trim().toLowerCase()
  if (!servesLocalWslMigrationSource(env, platform) || distro !== source.distro.toLowerCase()) {
    throw new Error(ROAND_MIGRATION_SOURCE_NOT_THIS_HOST)
  }
  // Re-registering a distro reuses its name, not its files; require its registry ID when supplied.
  const guid = env[ROAND_WSL_DISTRO_GUID_ENV]?.trim().toLowerCase()
  if (source.distroGuid !== undefined && guid !== source.distroGuid.toLowerCase()) {
    throw new Error(ROAND_MIGRATION_SOURCE_NOT_THIS_HOST)
  }
}
