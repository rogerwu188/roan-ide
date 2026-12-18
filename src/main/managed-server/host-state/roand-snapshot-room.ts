/** Check snapshot room before stopping a serving incumbent (#30491). */
import { roandRemoteBaseDir } from '../install/roand-remote-windows-node'
import { execRoandRemoteOr } from '../install/roand-remote-runtime-control'
import {
  ROAND_STATE_SNAPSHOT_DIR,
  type RoandActivationRecord
} from '../activation/roand-activation-record'
import {
  roandSnapshotShortfallKb,
  roandSnapshotShortfallMessage,
  roandSnapshotSpaceCommand,
  parseRoandSnapshotSpace
} from './roand-state-snapshot-space'
import { joinRemotePath } from '../../ssh/remote-host/ssh-remote-platform'
import { isUnconfirmedSshCommandTermination } from '../../ssh/remote-exec/remote-exec-command'
import type { RoandSlotOptions } from '../activation/roand-recovery-slot'

export const ROAND_SNAPSHOT_SPACE_INSUFFICIENT_CODE = 'roand_snapshot_space_insufficient'

export function roandSnapshotsRoot(options: Pick<RoandSlotOptions, 'host' | 'remoteHome'>): string {
  return joinRemotePath(
    options.host,
    roandRemoteBaseDir(options.host, options.remoteHome),
    ROAND_STATE_SNAPSHOT_DIR
  )
}

/** Unknown room proceeds to authoritative capture; return a refusal only for proven insufficient space. */
export async function roandSnapshotRoomRefusal(
  options: RoandSlotOptions,
  record: RoandActivationRecord,
  fullVersion: string
): Promise<string | null> {
  const baseDir = roandRemoteBaseDir(options.host, options.remoteHome)
  const command = roandSnapshotSpaceCommand(
    options.host,
    options.userDataDir,
    roandSnapshotsRoot(options),
    baseDir,
    record.snapshot ? [record.snapshot.dirName] : []
  )
  if (!command) {
    return null
  }
  const space = parseRoandSnapshotSpace(await measureRoom(options, command))
  const shortfall = roandSnapshotShortfallKb(space)
  return space && shortfall !== null
    ? roandSnapshotShortfallMessage(space, shortfall, {
        userDataDir: options.userDataDir,
        baseDir,
        fullVersion,
        active: record.active
      })
    : null
}

async function measureRoom(options: RoandSlotOptions, command: string): Promise<string> {
  try {
    return await execRoandRemoteOr(options, command)
  } catch (error) {
    // Unconfirmed read-only cleanup leaves room unknown; capture decides, unless caller cancelled.
    if (isUnconfirmedSshCommandTermination(error) && !options.signal?.aborted) {
      return ''
    }
    throw error
  }
}
