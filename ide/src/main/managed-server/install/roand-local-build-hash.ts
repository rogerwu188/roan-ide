import { join } from 'node:path'
import { hashRoandLauncher } from '../../../shared/remote-runtime/roand-distribution/roand-build-identity'
import { ROAND_LAUNCHER_FILENAME } from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'

export function computeLocalRoandBuildHash(localRoandDir: string): string {
  return hashRoandLauncher(join(localRoandDir, ROAND_LAUNCHER_FILENAME))
}
