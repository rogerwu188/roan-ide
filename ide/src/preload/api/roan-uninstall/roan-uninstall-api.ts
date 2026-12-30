import type {
  RoanUninstallFinishAction,
  RoanUninstallPlan,
  RoanUninstallRunStepArgs
} from '../../../shared/uninstall/roan-uninstall-types'

export type RoanUninstallApi = {
  /** Read-only: what the cleanup would change on this machine. */
  getPlan: () => Promise<RoanUninstallPlan>
  /** Runs one step and returns the whole plan with that step's entries updated. */
  runStep: (args: RoanUninstallRunStepArgs) => Promise<RoanUninstallPlan>
  finish: (action: RoanUninstallFinishAction) => Promise<void>
}
