import { captureAgentCliPolicy } from '../../roan-profiles/cloud-auth/active-team-capabilities'
import { BrowserWindow, ipcMain } from 'electron'
import type { RoanRuntimeService } from '../../runtime/roan-runtime'

export function registerAgentCliAutoUpdate(runtime: RoanRuntimeService): void {
  const service = runtime.agentCliAutoUpdate()
  let state = service.state
  service.changed = (next) => {
    state = next
    for (const window of BrowserWindow.getAllWindows()) {
      if (!window.isDestroyed()) {
        window.webContents.send('agentCliAutoUpdate:changed', state)
      }
    }
  }
  ipcMain.handle('agentCliAutoUpdate:getState', () => state)
  ipcMain.handle('agentCliAutoUpdate:evaluate', () => service.loaded?.schedule())
  ipcMain.handle('agentCliAutoUpdate:claimPrompt', async () => {
    const fence = captureAgentCliPolicy()
    return (await service.get()).claimPrompt(fence)
  })
}
