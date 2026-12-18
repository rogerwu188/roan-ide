import { ipcRenderer } from 'electron'
import type {
  RoanUninstallFinishAction,
  RoanUninstallPlan,
  RoanUninstallRunStepArgs
} from '../../../shared/uninstall/roan-uninstall-types'
import type { PreloadApi } from '../../api-types'

export const roanUninstallApi = {
  getPlan: (): Promise<RoanUninstallPlan> => ipcRenderer.invoke('roanUninstall:getPlan'),
  runStep: (args: RoanUninstallRunStepArgs): Promise<RoanUninstallPlan> =>
    ipcRenderer.invoke('roanUninstall:runStep', args),
  finish: (action: RoanUninstallFinishAction): Promise<void> =>
    ipcRenderer.invoke('roanUninstall:finish', action)
} satisfies PreloadApi['roanUninstall']
