import { DownloadJournal } from './roan-download-journal'
import { trackTransfer } from './roan-transfer-progress'
import { liveChatSite, onChatSite } from './live/live-site'
import { registerProjectHandlers } from './roan-project-ipc'
import { currentLiveWait, onLiveWaitChanged, stopLiveWait } from './live/live-wait'
import { translateMain } from '../i18n/main-translate'
import { app, BrowserWindow, dialog, ipcMain, shell } from 'electron'
import { randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { readReviewComments, writeReviewComments } from './roan-review-comments'
import type {
  RoanActionResult,
  RoanApplyWorkspaceInput,
  RoanPrepareWorkspaceInput,
  RoanChatAttachmentRemoveInput,
  RoanChatInputCopy,
  RoanChatAttachmentUploadInput,
  RoanChatOutputSaveInput,
  RoanDiffInput,
  RoanMergeInput,
  RoanReviewScope,
  RoanLineComment,
  RoanSubmitInput,
  RoanTaskListOptions
} from '../../shared/roan/types'
import {
  currentReviewOwner,
  submitTask,
  listTasks,
  getTask,
  getTaskEvents,
  listEvents,
  listWorkers,
  readPool,
  listModels,
  cancelTask
} from './roan-client'
import { getMemberQuota } from './member-quota'
import { installRoanSiteProvider } from './roan-service-site'
import { loadRoanKey } from './roan-keychain'
import { readAccountSettings } from './roan-settings'
import { fetchRef, getDiff, mergeRef, readRepoInfo } from './roan-git'
import {
  copyChatInput,
  removeChatAttachment,
  saveChatOutput,
  uploadChatAttachment
} from './roan-chat-attachments'
import { applyWorkspace, checkWorkspace, prepareWorkspace } from './roan-workspace'
import { previewChatOutput } from './roan-output-preview'
import { registerTaskStreams } from './roan-task-stream-ipc'
import { registerAccountHandlers } from './roan-account-ipc'
export { logoutRoan } from './roan-account-ipc'

export function registerRoanIpcHandlers(): void {
  installRoanSiteProvider({
    current: () => readAccountSettings(),
    credential: (origin) => loadRoanKey(origin)
  })
  ipcMain.handle('roan:chatSite', (_event, id: string, providerId?: string) =>
    liveChatSite(id, providerId)
  )
  onChatSite((id, site) => {
    for (const win of BrowserWindow.getAllWindows()) {
      if (!win.isDestroyed()) {
        win.webContents.send('roan:chatSiteChanged', id, site)
      }
    }
  })
  registerTaskStreams()
  registerProjectHandlers()
  registerAccountHandlers()
  ipcMain.handle('roan:getLiveWait', (_event, sessionId: string) => currentLiveWait(sessionId))
  ipcMain.handle('roan:stopLiveWait', (_event, sessionId: string, id: string) =>
    stopLiveWait(sessionId, id)
  )
  onLiveWaitChanged((sessionId) => {
    for (const win of BrowserWindow.getAllWindows()) {
      if (!win.isDestroyed()) {
        win.webContents.send(`roan:liveWaitChanged:${sessionId}`)
      }
    }
  })
  ipcMain.handle('roan:getMemberQuota', (_event, owner: string, afterTurn?: boolean) =>
    getMemberQuota(owner, afterTurn === true)
  )
  ipcMain.handle('roan:getPoolChatSupport', async () => {
    const { liveAccess } = await import('./live/live-client')
    return (await liveAccess()).support()
  })
  ipcMain.handle('roan:repoInfo', (_event, cwd: string) => readRepoInfo(cwd))

  ipcMain.handle('roan:submitTask', (_event, input: RoanSubmitInput) => submitTask(input))

  ipcMain.handle('roan:checkWorkspace', (_event, input: RoanPrepareWorkspaceInput) =>
    checkWorkspace(input)
  )

  ipcMain.handle('roan:prepareWorkspace', (_event, input: RoanPrepareWorkspaceInput) =>
    trackTransfer(_event.sender, input?.expectedOwner, true, () => prepareWorkspace(input))
  )

  ipcMain.handle('roan:applyWorkspace', (_event, input: RoanApplyWorkspaceInput) =>
    trackTransfer(_event.sender, input?.expectedOwner, false, () => applyWorkspace(input))
  )

  ipcMain.handle('roan:uploadChatAttachment', (_event, input: RoanChatAttachmentUploadInput) =>
    trackTransfer(_event.sender, input?.expectedOwner, true, () => uploadChatAttachment(input))
  )

  ipcMain.handle('roan:copyChatInput', (_event, input: RoanChatInputCopy) =>
    trackTransfer(_event.sender, input?.expectedOwner, false, () => copyChatInput(input))
  )

  ipcMain.handle('roan:removeChatAttachment', (_event, input: RoanChatAttachmentRemoveInput) =>
    removeChatAttachment(input)
  )

  ipcMain.handle('roan:previewChatOutput', (_event, input: RoanChatOutputSaveInput) =>
    trackTransfer(_event.sender, input?.expectedOwner, false, () => previewChatOutput(input))
  )

  const journal = new DownloadJournal(app.getPath('userData'), app.getPath('downloads'))
  const downloadOwner = () => readAccountSettings().activeOwner ?? currentReviewOwner()
  ipcMain.handle(
    'roan:pendingChatDownloads',
    async (_event, scope: Omit<RoanChatOutputSaveInput, 'id'>) =>
      scope?.expectedOwner && scope.expectedOwner === (await downloadOwner())
        ? journal.pending(scope)
        : []
  )
  ipcMain.handle('roan:cancelChatDownload', async (_event, input: RoanChatOutputSaveInput) => {
    if (input?.expectedOwner && input.expectedOwner === (await downloadOwner())) {
      return journal.cancel(input)
    }
  })
  const downloads = new WeakMap<
    Electron.WebContents,
    Map<string, { path: string; owner: string }>
  >()
  ipcMain.handle('roan:revealChatOutput', (event, token: string) => {
    const file = downloads.get(event.sender)?.get(token)
    if (!file || file.owner !== readAccountSettings().activeOwner) {
      return false
    }
    shell.showItemInFolder(file.path)
    return true
  })
  ipcMain.handle(
    'roan:saveChatOutput',
    async (event, input: RoanChatOutputSaveInput, destination?: string) => {
      if (destination === 'downloads') {
        const owner = readAccountSettings().activeOwner
        const revealToken = randomUUID()
        const result = await trackTransfer(event.sender, input?.expectedOwner, false, () =>
          journal.run(input, (job) =>
            saveChatOutput(
              input,
              {
                directory: app.getPath('downloads'),
                saved(path) {
                  if (!owner) {
                    return
                  }
                  const files =
                    downloads.get(event.sender) ??
                    new Map<string, { path: string; owner: string }>()
                  if (files.size >= 256) {
                    files.delete(files.keys().next().value!)
                  }
                  files.set(revealToken, { path, owner })
                  downloads.set(event.sender, files)
                }
              },
              job
            )
          )
        )
        return result.ok ? { ...result, revealToken } : result
      }
      return trackTransfer(event.sender, input?.expectedOwner, false, () =>
        journal.run(input, (job) =>
          saveChatOutput(
            input,
            async (defaultName) => {
              // 保存位置只来自主进程保存对话框；渲染层不能指定路径。
              const parent = BrowserWindow.fromWebContents(event.sender)
              const options = { defaultPath: join(app.getPath('downloads'), defaultName) }
              const picked = parent
                ? await dialog.showSaveDialog(parent, options)
                : await dialog.showSaveDialog(options)
              return picked.canceled ? undefined : picked.filePath
            },
            job
          )
        )
      )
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

  ipcMain.handle('roan:listWorkers', async (_event, view?: 'pool') => {
    if (view === 'pool') {
      return readPool()
    }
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
