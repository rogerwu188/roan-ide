import { app, BrowserWindow, dialog, ipcMain, shell } from 'electron'
import { join } from 'node:path'
import { readReviewComments, writeReviewComments } from './roan-review-comments'
import type {
  RoanActionResult,
  RoanChatAttachmentRemoveInput,
  RoanChatAttachmentUploadInput,
  RoanChatOutputSaveInput,
  RoanCreateProjectOptions,
  RoanDiffInput,
  RoanMergeInput,
  RoanProjectOption,
  RoanReviewScope,
  RoanLineComment,
  RoanSettings,
  RoanSubmitInput,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import {
  currentReviewOwner,
  submitTask,
  listProjects,
  createProject,
  addProjectRepo,
  listTasks,
  getTask,
  getTaskEvents,
  listEvents,
  listWorkers,
  cancelTask
} from './roan-client'
import { deleteRoanKey } from './roan-keychain'
import { readRoanSettings, writeRoanSettings } from './roan-settings'
import { fetchRef, getDiff, mergeRef, readRepoInfo } from './roan-git'
import { broadcastAuth, getRoanAuthStatus } from './roan-auth-status'
import { cancelRoanWebAuth, consumeRoanWebAuthResult, startRoanWebAuth } from './roan-web-auth'

import { measurePoolLatency, registerRoanPoolAccounts } from './roan-pool'
import {
  removeChatAttachment,
  saveChatOutput,
  uploadChatAttachment
} from './roan-chat-attachments'
import { clearChatDrafts } from './roan-chat-drafts'

export async function logoutRoan(): Promise<RoanActionResult> {
  await cancelRoanWebAuth()
  await deleteRoanKey()
  clearChatDrafts()
  writeRoanSettings({ lastProject: undefined })
  broadcastAuth(await getRoanAuthStatus())
  return { ok: true }
}

function createProjectResult(
  res: Awaited<ReturnType<typeof createProject>>
): RoanActionResult & { project?: RoanProjectOption } {
  if (!res.ok) {
    return {
      ok: false,
      errorCode: res.errorCode,
      errorMsg:
        res.status === 422
          ? '项目名无效：请填写 32 字以内的文字，不能包含 / 或换行'
          : res.errorMsg
    }
  }
  return { ok: true, project: res.data }
}

export function registerRoanIpcHandlers(): void {
  registerRoanPoolAccounts()
  ipcMain.handle('roan:measurePoolLatency', (_event, provider: 'claude' | 'codex') => {
    if (provider !== 'claude' && provider !== 'codex') {
      return { ok: false, errorMsg: '不支持的提供商' }
    }
    return measurePoolLatency(provider)
  })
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

  ipcMain.handle('roan:getSettings', (): RoanSettings => readRoanSettings())

  ipcMain.handle('roan:updateSettings', (_event, patch: Partial<RoanSettings>): RoanSettings => {
    const allowed: Partial<RoanSettings> = {}
    for (const field of [
      'roanPoolClaudeEnabled',
      'roanPoolCodexEnabled',
      'autoUpdateEnabled',
      'pluginMarketplaceEnabled'
    ] as const) {
      if (typeof patch?.[field] === 'boolean') {
        allowed[field] = patch[field]
      }
    }
    if (patch && 'lastProject' in patch) {
      allowed.lastProject = patch.lastProject
    }
    return writeRoanSettings(allowed)
  })

  ipcMain.handle('roan:repoInfo', (_event, cwd: string) => readRepoInfo(cwd))

  ipcMain.handle('roan:submitTask', (_event, input: RoanSubmitInput) => submitTask(input))

  ipcMain.handle('roan:uploadChatAttachment', (_event, input: RoanChatAttachmentUploadInput) =>
    uploadChatAttachment(input)
  )

  ipcMain.handle('roan:removeChatAttachment', (_event, input: RoanChatAttachmentRemoveInput) =>
    removeChatAttachment(input)
  )

  ipcMain.handle('roan:saveChatOutput', (event, input: RoanChatOutputSaveInput) =>
    saveChatOutput(input, async (defaultName) => {
      // 保存位置只来自主进程保存对话框；渲染层不能指定路径。
      const parent = BrowserWindow.fromWebContents(event.sender)
      const options = { defaultPath: join(app.getPath('downloads'), defaultName) }
      const picked = parent
        ? await dialog.showSaveDialog(parent, options)
        : await dialog.showSaveDialog(options)
      return picked.canceled ? undefined : picked.filePath
    })
  )

  ipcMain.handle('roan:listProjects', async () => {
    const res = await listProjects()
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, projects: res.data?.projects ?? [] }
  })

  ipcMain.handle(
    'roan:createProject',
    async (_event, rawName: string, rawOptions?: RoanCreateProjectOptions) => {
      const name = typeof rawName === 'string' ? rawName.trim() : ''
      if (!name) {
        return { ok: false, errorCode: 'EMPTY_PROJECT_NAME', errorMsg: '请填写项目名' }
      }
      let options: RoanCreateProjectOptions | undefined
      if (rawOptions && typeof rawOptions === 'object') {
        const adapter = rawOptions.defaultAdapter ?? ''
        if (adapter !== '' && adapter !== 'claude_code' && adapter !== 'codex') {
          return { ok: false, errorCode: 'BAD_ADAPTER', errorMsg: '不支持的执行器' }
        }
        options = { defaultAdapter: adapter }
      }
      return createProjectResult(await createProject(name, options))
    }
  )

  ipcMain.handle('roan:addProjectRepo', async (_event, rawProject: string, rawRepo: string) => {
    const project = typeof rawProject === 'string' ? rawProject.trim() : ''
    const repo = typeof rawRepo === 'string' ? rawRepo.trim() : ''
    if (!project || !repo) {
      return { ok: false, errorCode: 'BAD_REQUEST', errorMsg: '缺少项目或仓库' }
    }
    const res = await addProjectRepo(project, repo)
    return res.ok ? { ok: true } : { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
  })

  ipcMain.handle(
    'roan:listTasks',
    async (_event, options?: { limit?: number; status?: string; project?: string }) => {
      const res = await listTasks(options ?? {})
      if (!res.ok) {
        return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
      }
      return { ok: true, tasks: res.data?.tasks ?? [] }
    }
  )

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
      return { ok: false, error: res.errorMsg }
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
        return { ok: false, errorMsg: '评论未保存，请确认当前账号和本地存储可用' }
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
