import type * as ChatDrafts from './roan-chat-drafts'
import { join } from 'node:path'
import { beforeEach, expect, it, vi } from 'vitest'
import { roanApi } from '../../preload/api/roan/roan-bridge'
import { logoutRoan, registerRoanIpcHandlers } from './roan-ipc'

// 只验证 IPC 通道与主进程保存对话框的接线；业务逻辑见 roan-chat-attachments.test.ts。
const mocks = vi.hoisted(() => ({
  handlers: new Map<string, (event: unknown, ...args: unknown[]) => unknown>(),
  invoked: [] as { channel: string; args: unknown[] }[],
  dialogCalls: [] as { parent: unknown; options: { defaultPath?: string } }[],
  dialogResult: { canceled: false, filePath: '/synthetic/out/report.md' } as {
    canceled: boolean
    filePath?: string
  },
  chosen: [] as (string | undefined)[],
  calls: [] as { name: string; input: unknown }[],
  cleared: 0
}))

vi.mock('electron', () => ({
  app: { getPath: (name: string) => `/synthetic/${name}` },
  shell: { openExternal: async () => undefined },
  BrowserWindow: {
    fromWebContents: (sender: unknown) => (sender === 'sender-1' ? 'window-1' : null),
    getAllWindows: () => []
  },
  dialog: {
    showSaveDialog: async (...args: unknown[]) => {
      const [parent, options] = args.length === 2 ? args : [undefined, args[0]]
      mocks.dialogCalls.push({ parent, options: options as { defaultPath?: string } })
      return mocks.dialogResult
    }
  },
  ipcMain: {
    handle: (channel: string, handler: (event: unknown, ...args: unknown[]) => unknown) =>
      mocks.handlers.set(channel, handler)
  },
  ipcRenderer: {
    invoke: async (channel: string, ...args: unknown[]) => {
      mocks.invoked.push({ channel, args })
      return { ok: true }
    },
    on: () => undefined,
    removeListener: () => undefined
  }
}))
vi.mock('./roan-chat-attachments', () => ({
  uploadChatAttachment: async (input: unknown) => {
    mocks.calls.push({ name: 'upload', input })
    return { ok: true, id: 'a_0000000000000001', draftId: ('t_' + String(1).padStart(16, '0')) }
  },
  removeChatAttachment: async (input: unknown) => {
    mocks.calls.push({ name: 'remove', input })
    return { ok: true }
  },
  saveChatOutput: async (input: unknown, choose: (name: string) => Promise<string | undefined>) => {
    mocks.calls.push({ name: 'save', input })
    mocks.chosen.push(await choose('report.md'))
    return { ok: true }
  }
}))
vi.mock('./roan-chat-drafts', async (importOriginal) => ({
  ...(await importOriginal<typeof ChatDrafts>()),
  clearChatDrafts: () => {
    mocks.cleared++
  }
}))
vi.mock('./roan-web-auth', () => ({
  cancelRoanWebAuth: async () => ({ ok: true }),
  consumeRoanWebAuthResult: async () => null,
  startRoanWebAuth: async () => ({ ok: true })
}))
vi.mock('./roan-auth-status', () => ({
  broadcastAuth: () => undefined,
  getRoanAuthStatus: async () => ({ configured: false })
}))
vi.mock('./roan-git', () => ({
  fetchRef: async () => ({ ok: true }),
  getDiff: async () => ({ ok: true }),
  mergeRef: async () => ({ ok: true }),
  readRepoInfo: async () => ({ ok: true })
}))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () => ({ source: 'none', key: null }),
  deleteRoanKey: async () => undefined,
  redactKey: (text: string) => text
}))
vi.mock('./roan-settings', () => ({
  activateAccount: () => undefined,
  readAccountSettings: () => ({ activeOwner: 'test-owner' }),
  readRoanSettings: () => ({ baseUrl: 'https://scheduler.example.invalid' }),
  resolveRoanBaseUrl: () => 'https://scheduler.example.invalid',
  writeRoanSettings: (patch: object) => ({ baseUrl: 'https://scheduler.example.invalid', ...patch })
}))

beforeEach(() => {
  mocks.handlers.clear()
  mocks.invoked = []
  mocks.dialogCalls = []
  mocks.chosen = []
  mocks.calls = []
  mocks.cleared = 0
  mocks.dialogResult = { canceled: false, filePath: '/synthetic/out/report.md' }
  registerRoanIpcHandlers()
})

it('registers the three chat channels and passes the renderer input through unchanged', async () => {
  for (const channel of [
    'roan:uploadChatAttachment',
    'roan:removeChatAttachment',
    'roan:saveChatOutput'
  ]) {
    expect(mocks.handlers.has(channel)).toBe(true)
  }
  const upload = {
    expectedOwner: 'o',
    project: 'p',
    name: 'a.txt',
    mime: 'text/plain',
    bytes: new Uint8Array([1, 2])
  }
  expect(
    await mocks.handlers.get('roan:uploadChatAttachment')!({ sender: 'sender-1' }, upload)
  ).toEqual({
    ok: true,
    id: 'a_0000000000000001',
    draftId: ('t_' + String(1).padStart(16, '0'))
  })
  const remove = { expectedOwner: 'o', project: 'p', id: 'a_0000000000000001' }
  await mocks.handlers.get('roan:removeChatAttachment')!({ sender: 'sender-1' }, remove)
  expect(mocks.calls).toEqual([
    { name: 'upload', input: upload },
    { name: 'remove', input: remove }
  ])
})

it('picks the save location only through the main-process dialog, parented to the sender window', async () => {
  const input = {
    expectedOwner: 'o',
    project: 'p',
    taskId: ('t_' + String(2).padStart(16, '0')),
    id: 'a_0000000000000003'
  }
  await mocks.handlers.get('roan:saveChatOutput')!({ sender: 'sender-1' }, input)
  expect(mocks.dialogCalls).toEqual([
    { parent: 'window-1', options: { defaultPath: join('/synthetic/downloads', 'report.md') } }
  ])
  expect(mocks.chosen).toEqual(['/synthetic/out/report.md'])

  mocks.dialogResult = { canceled: true }
  await mocks.handlers.get('roan:saveChatOutput')!({ sender: 'other' }, input)
  expect(mocks.dialogCalls[1].parent).toBeUndefined()
  expect(mocks.chosen[1]).toBeUndefined()
})

it('logout forgets every chat draft', async () => {
  await logoutRoan()
  expect(mocks.cleared).toBe(1)
})

it('preload exposes the optional chat methods on the agreed channels', async () => {
  const upload = {
    expectedOwner: 'o',
    project: 'p',
    name: 'a.txt',
    mime: 'text/plain',
    bytes: new Uint8Array([1]),
    draftId: ('t_' + String(1).padStart(16, '0'))
  }
  await roanApi.uploadChatAttachment?.(upload)
  await roanApi.removeChatAttachment?.({
    expectedOwner: 'o',
    project: 'p',
    id: 'a_0000000000000001'
  })
  await roanApi.saveChatOutput?.({ expectedOwner: 'o', project: 'p', taskId: 't_1', id: 'a_1' })
  await roanApi.submitTask({ prompt: 'x', project: 'p', attachments: ['a_0000000000000001'] })
  expect(mocks.invoked.map((c) => c.channel)).toEqual([
    'roan:uploadChatAttachment',
    'roan:removeChatAttachment',
    'roan:saveChatOutput',
    'roan:submitTask'
  ])
  expect(mocks.invoked[0].args).toEqual([upload])
  expect(mocks.invoked[3].args).toEqual([
    { prompt: 'x', project: 'p', attachments: ['a_0000000000000001'] }
  ])
})
