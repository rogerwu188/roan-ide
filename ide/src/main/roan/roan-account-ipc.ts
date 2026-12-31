import { beginControllerAccountChange } from './controller/lifecycle'
import { findRoanSites } from './roan-sites'
import { ipcMain } from 'electron'
import type {
  RoanActionResult,
  RoanSettings,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import { isRoanExecutionAdmin } from '../../shared/roan/execution-policy'
import {
  changeNativeExecution,
  executionGeneration,
  executionSettings,
  executionStatus,
  nativeDisabledMessage,
  resetNativeExecution
} from './roan-execution-session'
import { deleteRoanKey } from './roan-keychain'
import { consumeLoginSite } from './roan-auth-links'
import { switchRoanAccount } from './roan-auth-flow'
import { activateAccount, readAccountSettings, writeRoanSettings } from './roan-settings'
import { broadcastAuth, getRoanAuthStatus } from './roan-auth-status'
import { cancelRoanWebAuth, consumeRoanWebAuthResult, startRoanWebAuth } from './roan-web-auth'
import { clearChatDrafts } from './roan-chat-drafts'
import { closeTaskStreams } from './roan-task-stream-ipc'

export async function logoutRoan(): Promise<RoanActionResult> {
  const finishAccountChange = beginControllerAccountChange()
  try {
    closeTaskStreams()
    resetNativeExecution()
    await cancelRoanWebAuth()
    const owner = readAccountSettings().activeOwner
    await deleteRoanKey()
    clearChatDrafts(owner ?? undefined)
    activateAccount(null)
  } finally {
    finishAccountChange()
  }
  resetNativeExecution()
  broadcastAuth(await getRoanAuthStatus())
  return { ok: true }
}

export function registerAccountHandlers(): void {
  ipcMain.handle('roan:consumeLoginSite', () => consumeLoginSite())
  ipcMain.handle('roan:switchAccount', (_event, owner: string) => switchRoanAccount(owner))
  ipcMain.handle('roan:findSites', (_event, email: string) => findRoanSites(email))
  ipcMain.handle('roan:getAuthStatus', () => getRoanAuthStatus())

  ipcMain.handle('roan:logout', () => logoutRoan())

  ipcMain.handle(
    'roan:startWebAuth',
    (
      _event,
      rawBaseUrl?: string,
      options?: { loopback?: boolean; email?: string }
    ): Promise<RoanWebAuthStartResult> => startRoanWebAuth(rawBaseUrl, options)
  )

  ipcMain.handle('roan:cancelWebAuth', () => cancelRoanWebAuth())

  ipcMain.handle('roan:consumeWebAuthResult', () => consumeRoanWebAuthResult())

  ipcMain.handle('roan:getSettings', (): RoanSettings => executionSettings())

  ipcMain.handle(
    'roan:updateSettings',
    async (_event, patch: Partial<RoanSettings>): Promise<RoanSettings> => {
      const allowed: Partial<RoanSettings> = {}
      for (const field of ['autoUpdateEnabled', 'pluginMarketplaceEnabled'] as const) {
        if (typeof patch?.[field] === 'boolean') {
          allowed[field] = patch[field]
        }
      }
      if (patch && 'lastProject' in patch) {
        allowed.lastProject = patch.lastProject
      }
      if (patch && 'lastModel' in patch) {
        allowed.lastModel = typeof patch.lastModel === 'string' ? patch.lastModel : undefined
      }
      const toggle =
        typeof patch?.localExecutionEnabled === 'boolean' ? patch.localExecutionEnabled : undefined
      if (toggle === undefined) {
        return executionSettings(writeRoanSettings(allowed))
      }
      if (toggle === false) {
        resetNativeExecution()
        const settings = executionSettings(writeRoanSettings(allowed))
        broadcastAuth(await getRoanAuthStatus())
        return settings
      }
      const generation = executionGeneration()
      const status = await getRoanAuthStatus()
      if (generation !== executionGeneration() || !isRoanExecutionAdmin(status)) {
        throw new Error(nativeDisabledMessage())
      }
      const settings = writeRoanSettings(allowed)
      changeNativeExecution(status, toggle)
      broadcastAuth(executionStatus(status))
      return executionSettings(settings)
    }
  )
}
