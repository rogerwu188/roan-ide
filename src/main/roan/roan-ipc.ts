import { app, ipcMain, shell } from 'electron'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import type {
  RoanActionResult,
  RoanLineComment,
  RoanLoginResult,
  RoanSettings,
  RoanSubmitInput,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import {
  submitTask,
  getMeWithKey,
  listProjects,
  createProject,
  listTasks,
  getTask,
  getTaskEvents,
  listEvents,
  listWorkers,
  cancelTask
} from './roan-client'
import { deleteRoanKey, saveRoanKey } from './roan-keychain'
import { normalizeRoanBaseUrl, readRoanSettings, writeRoanSettings } from './roan-settings'
import { fetchRef, getDiff, mergeRef, readRepoInfo } from './roan-git'
import { broadcastAuth, getRoanAuthStatus } from './roan-auth-status'
import {
  cancelRoanWebAuth,
  consumeRoanWebAuthResult,
  exchangeRoanCode,
  startRoanWebAuth
} from './roan-web-auth'

function loginFailureMessage(status: number, errorCode?: string, errorMsg?: string): string {
  const raw = (errorMsg ?? '').trim()
  const detail =
    raw && raw !== `调度中心返回 ${status}` && raw !== '个人密钥无效或已失效' ? `：${raw}` : ''
  if (status === 401) {
    return `鉴权失败（401）：个人密钥无效或已失效${detail}`
  }
  if (status === 403) {
    return `鉴权失败（403）：无权访问该调度中心，或密钥已被禁用${detail}`
  }
  return raw || errorCode || '密钥校验失败'
}

async function loginWithKey(rawKey: string, rawBaseUrl?: string): Promise<RoanLoginResult> {
  const key = (rawKey ?? '').trim()
  if (!key) {
    return { ok: false, errorCode: 'EMPTY_KEY', errorMsg: '请输入个人接入密钥' }
  }
  let baseUrl: string | undefined
  if (typeof rawBaseUrl === 'string' && rawBaseUrl.trim()) {
    const normalized = normalizeRoanBaseUrl(rawBaseUrl)
    if (!normalized.ok) {
      return { ok: false, errorCode: 'INVALID_BASE_URL', errorMsg: normalized.errorMsg }
    }
    baseUrl = normalized.url
    writeRoanSettings({ baseUrl })
  }
  const check = await getMeWithKey(key, baseUrl)
  if (!check.ok) {
    return {
      ok: false,
      errorCode: check.errorCode,
      errorMsg: loginFailureMessage(check.status, check.errorCode, check.errorMsg)
    }
  }
  // ROAN_TEST_KEY（开发/截图用）已通过环境变量提供时不再写入钥匙串。
  const envKey = process.env.ROAN_TEST_KEY?.trim()
  if (!(envKey && envKey === key)) {
    try {
      await saveRoanKey(key)
    } catch (error) {
      return {
        ok: false,
        errorCode: 'KEYCHAIN_FAILED',
        errorMsg: error instanceof Error ? error.message : '无法写入系统钥匙串'
      }
    }
  }
  const status = await getRoanAuthStatus()
  broadcastAuth(status)
  return { ok: true, auth: status }
}

function commentsPath(): string {
  return join(app.getPath('userData'), 'roan-line-comments.json')
}

function readComments(): RoanLineComment[] {
  try {
    const raw = JSON.parse(readFileSync(commentsPath(), 'utf8')) as unknown
    return Array.isArray(raw) ? (raw as RoanLineComment[]) : []
  } catch {
    return []
  }
}

export async function logoutRoan(): Promise<RoanActionResult> {
  await deleteRoanKey()
  broadcastAuth(await getRoanAuthStatus())
  return { ok: true }
}

export function registerRoanIpcHandlers(): void {
  ipcMain.handle('roan:getAuthStatus', () => getRoanAuthStatus())

  ipcMain.handle('roan:loginWithKey', (_event, key: string, baseUrl?: string) =>
    loginWithKey(key, baseUrl)
  )

  ipcMain.handle('roan:logout', () => logoutRoan())

  ipcMain.handle(
    'roan:startWebAuth',
    (_event, rawBaseUrl?: string, options?: { loopback?: boolean }): Promise<RoanWebAuthStartResult> =>
      startRoanWebAuth(rawBaseUrl, options)
  )

  ipcMain.handle('roan:cancelWebAuth', () => cancelRoanWebAuth())

  ipcMain.handle('roan:exchangeCode', (_event, code: string, baseUrl?: string) =>
    exchangeRoanCode(code, baseUrl)
  )

  ipcMain.handle('roan:consumeWebAuthResult', () => consumeRoanWebAuthResult())

  ipcMain.handle('roan:getSettings', (): RoanSettings => readRoanSettings())

  ipcMain.handle('roan:updateSettings', (_event, patch: Partial<RoanSettings>): RoanSettings => {
    return writeRoanSettings(patch ?? {})
  })

  ipcMain.handle('roan:repoInfo', (_event, cwd: string) => readRepoInfo(cwd))

  ipcMain.handle('roan:submitTask', (_event, input: RoanSubmitInput) => submitTask(input))

  ipcMain.handle('roan:listProjects', async () => {
    const res = await listProjects()
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, projects: res.data?.projects ?? [] }
  })

  ipcMain.handle('roan:createProject', async (_event, rawName: string) => {
    const name = typeof rawName === 'string' ? rawName.trim() : ''
    if (!name) {
      return { ok: false, errorCode: 'EMPTY_PROJECT_NAME', errorMsg: '请填写项目名' }
    }
    const res = await createProject(name)
    if (!res.ok) {
      return {
        ok: false,
        errorCode: res.errorCode,
        errorMsg: res.status === 422 ? '项目名无效：请填写 32 字以内的文字，不能包含 / 或换行' : res.errorMsg
      }
    }
    return { ok: true, project: res.data }
  })

  ipcMain.handle('roan:listTasks', async (_event, options?: { limit?: number; status?: string; project?: string }) => {
    const res = await listTasks(options ?? {})
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, tasks: res.data?.tasks ?? [] }
  })

  ipcMain.handle('roan:getTask', async (_event, taskId: string) => {
    const res = await getTask(taskId)
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, task: res.data }
  })

  ipcMain.handle('roan:getTaskEvents', async (_event, taskId: string) => {
    const res = await getTaskEvents(taskId)
    if (!res.ok) return { ok: false, error: res.errorMsg }
    return { ok: true, events: res.data?.events ?? [] }
  })

  ipcMain.handle('roan:listEvents', async (_event, options?: { since?: string; limit?: number }) => {
    const res = await listEvents(options ?? {})
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, events: res.data?.events ?? [], next: res.data?.next }
  })

  ipcMain.handle('roan:listWorkers', async () => {
    const res = await listWorkers()
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, workers: res.data?.workers ?? [], server: res.data?.server }
  })

  ipcMain.handle('roan:cancelTask', async (_event, taskId: string) => {
    const res = await cancelTask(taskId)
    if (!res.ok) return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    return { ok: true, task: res.data }
  })

  ipcMain.handle('roan:fetchRef', (_event, input: { cwd: string; ref: string; remote?: string }) =>
    fetchRef(input ?? { cwd: '', ref: '' })
  )

  ipcMain.handle(
    'roan:getDiff',
    (_event, input: { cwd: string; ref: string; baseRef?: string; fetch?: boolean; remote?: string }) =>
      getDiff(input ?? { cwd: '', ref: '' })
  )

  ipcMain.handle('roan:mergeRef', (_event, input: { cwd: string; ref: string }) =>
    mergeRef(input ?? { cwd: '', ref: '' })
  )

  ipcMain.handle('roan:getComments', (): RoanLineComment[] => readComments())

  ipcMain.handle('roan:setComments', (_event, comments: RoanLineComment[]): RoanActionResult => {
    try {
      const safe = Array.isArray(comments)
        ? comments
            .filter((c) => c && typeof c.file === 'string' && typeof c.text === 'string')
            .map((c) => ({
              id: typeof c.id === 'string' && c.id ? c.id : randomUUID(),
              file: c.file,
              line: Number(c.line) || 0,
              side: c.side === 'old' ? 'old' : 'new',
              text: String(c.text),
              createdAt: typeof c.createdAt === 'string' ? c.createdAt : new Date().toISOString()
            }))
        : []
      writeFileSync(commentsPath(), `${JSON.stringify(safe, null, 2)}\n`, { mode: 0o600 })
      return { ok: true }
    } catch (error) {
      return { ok: false, errorMsg: error instanceof Error ? error.message : String(error) }
    }
  })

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
