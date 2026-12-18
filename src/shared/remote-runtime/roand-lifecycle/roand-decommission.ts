import type { RoandManagedRefusal } from './roand-managed-runtime'
import type { RoandDaemonRetirementVerdict } from './roand-stop-request'

export type RoandDecommissionResult =
  | {
      outcome: 'decommissioned'
      version: string
      /** The daemon's fate: `retired`, or kept with its terminals (`live`/`unverifiable`). */
      retirement: RoandDaemonRetirementVerdict
    }
  | RoandManagedRefusal
