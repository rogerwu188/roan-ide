import { beginControllerAccountChange } from './controller/lifecycle'
import { registerProjectHandlers } from './roan-project-ipc'
import { translateMain } from '../i18n/main-translate'
import { app, BrowserWindow, dialog, ipcMain, shell } from 'electron'
import { randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { readReviewComments, writeReviewComments } from './roan-review-comments'
import type {
  RoanActionResult,
  RoanChatAttachmentRemoveInput,
  RoanChatInputCopy,
  RoanChatAttachmentUploadInput,
  RoanChatOutputSaveInput,
  RoanDiffInput,
  RoanMergeInput,
  RoanReviewScope,
  RoanLineComment,
  RoanSettings,
  RoanSubmitInput,
  RoanTaskListOptions,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import {
  currentReviewOwner,
  submitTask,
  listTasks,
  getTask,
  getTaskEvents,
  listEvents,
  listWorkers,
  listModels,
  cancelTask
} from './roan-client'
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
import { writeRoanSettings } from './roan-settings'
import { fetchRef, getDiff, mergeRef, readRepoInfo } from './roan-git'
import { broadcastAuth, getRoanAuthStatus } from './roan-auth-status'
import { cancelRoanWebAuth, consumeRoanWebAuthResult, startRoanWebAuth } from './roan-web-auth'

import {
  copyChatInput,
  removeChatAttachment,
  saveChatOutput,
  uploadChatAttachment
} from './roan-chat-attachments'
import { previewChatOutput } from './roan-output-preview'
import { clearChatDrafts } from './roan-chat-drafts'
import { closeTaskStreams, registerTaskStreams } from './roan-task-stream-ipc'

export async function logoutRoan(): Promise<RoanActionResult> {
  const finishAccountChange = beginControllerAccountChange()
  try {
    closeTaskStreams()
    resetNativeExecution()
    await cancelRoanWebAuth()
    await deleteRoanKey()
  } finally {
    finishAccountChange()
  }
  resetNativeExecution()
  clearChatDrafts()
  writeRoanSettings({ lastProject: undefined })
  broadcastAuth(await getRoanAuthStatus())
  return { ok: true }
}

export function registerRoanIpcHandlers(): void {
  registerTaskStreams()
  registerProjectHandlers()
  ipcMain.handle('roan:getAuthStatus', () => getRoanAuthStatus())

  ipcMain.handle('roan:logout', () => logoutRoan())

  ipcMain.handle(
    'roan:startWebAuth',
    (
      _event,
      rawBaseUrl?: string,
      options?: { loopback?: boolean }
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

  ipcMain.handle('roan:repoInfo', (_event, cwd: string) => readRepoInfo(cwd))

  ipcMain.handle('roan:submitTask', (_event, input: RoanSubmitInput) => submitTask(input))

  ipcMain.handle('roan:uploadChatAttachment', (_event, input: RoanChatAttachmentUploadInput) =>
    uploadChatAttachment(input)
  )

  ipcMain.handle('roan:copyChatInput', (_event, input: RoanChatInputCopy) => copyChatInput(input))

  ipcMain.handle('roan:removeChatAttachment', (_event, input: RoanChatAttachmentRemoveInput) =>
    removeChatAttachment(input)
  )

  ipcMain.handle('roan:previewChatOutput', (_event, input: RoanChatOutputSaveInput) =>
    previewChatOutput(input)
  )

  const downloads = new WeakMap<Electron.WebContents, Map<string, string>>()
  ipcMain.handle('roan:revealChatOutput', (event, token: string) => {
    const path = downloads.get(event.sender)?.get(token)
    if (!path) {
      return false
    }
    shell.showItemInFolder(path)
    return true
  })
  ipcMain.handle(
    'roan:saveChatOutput',
    async (event, input: RoanChatOutputSaveInput, destination?: string) => {
      if (destination === 'downloads') {
        const revealToken = randomUUID()
        const result = await saveChatOutput(input, {
          directory: app.getPath('downloads'),
          saved(path) {
            const files = downloads.get(event.sender) ?? new Map<string, string>()
            if (files.size >= 256) {
              files.delete(files.keys().next().value!)
            }
            files.set(revealToken, path)
            downloads.set(event.sender, files)
          }
        })
        return result.ok ? { ...result, revealToken } : result
      }
      return saveChatOutput(input, async (defaultName) => {
        // 保存位置只来自主进程保存对话框；渲染层不能指定路径。
        const parent = BrowserWindow.fromWebContents(event.sender)
        const options = { defaultPath: join(app.getPath('downloads'), defaultName) }
        const picked = parent
          ? await dialog.showSaveDialog(parent, options)
          : await dialog.showSaveDialog(options)
        return picked.canceled ? undefined : picked.filePath
      })
    }
  )

  ipcMain.handle('roan:listTasks', async (_event, options?: RoanTaskListOptions) => {
    const res = await listTasks(options ?? {})
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, tasks: res.data?.tasks ?? [] }
  })

  ipcMain.handle('roan:getTask', async (_event, taskId: string) => {
    const res = await getTask(taskId)
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, task: res.data }
  })

  ipcMain.handle('roan:getTaskEvents', async (_event, taskId: string) => {
    const res = await getTaskEvents(taskId)
    if (!res.ok) {
      return { ok: false, error: res.errorMsg, forbidden: res.status === 403 || res.status === 401 }
    }
    return { ok: true, events: res.data?.events ?? [] }
  })

  ipcMain.handle(
    'roan:listEvents',
    async (_event, options?: { since?: string; limit?: number }) => {
      const res = await listEvents(options ?? {})
      if (!res.ok) {
        return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
      }
      return { ok: true, events: res.data?.events ?? [], next: res.data?.next }
    }
  )

  ipcMain.handle('roan:listWorkers', async () => {
    const res = await listWorkers()
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, workers: res.data?.workers ?? [], server: res.data?.server }
  })

  ipcMain.handle('roan:listModels', async () => {
    const res = await listModels()
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, models: res.data ?? {} }
  })

  ipcMain.handle('roan:cancelTask', async (_event, taskId: string) => {
    const res = await cancelTask(taskId)
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, task: res.data }
  })

  ipcMain.handle('roan:fetchRef', (_event, input: { cwd: string; ref: string; remote?: string }) =>
    fetchRef(input ?? { cwd: '', ref: '' })
  )

  ipcMain.handle('roan:getDiff', (_event, input: RoanDiffInput) =>
    getDiff(input ?? { cwd: '', ref: '' })
  )

  ipcMain.handle('roan:mergeRef', (_event, input: RoanMergeInput) => mergeRef(input))

  ipcMain.handle('roan:getComments', async (_event, scope: RoanReviewScope) =>
    readReviewComments(app.getPath('userData'), scope, await currentReviewOwner())
  )

  ipcMain.handle(
    'roan:setComments',
    async (
      _event,
      scope: RoanReviewScope,
      comments: RoanLineComment[]
    ): Promise<RoanActionResult> => {
      try {
        await writeReviewComments(
          app.getPath('userData'),
          scope,
          await currentReviewOwner(),
          comments
        )
        return { ok: true }
      } catch {
        return {
          ok: false,
          errorMsg: translateMain(
            'roan.commentNotSavedCheckYourAccountAndLocal',
            'Comment not saved. Check your account and local storage.'
          )
        }
      }
    }
  )

  ipcMain.handle('roan:openExternal', async (_event, url: string) => {
    try {
      const parsed = new URL(url)
      if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
        await shell.openExternal(parsed.toString())
      }
    } catch {
      // 忽略非法 URL
    }
  })
}
