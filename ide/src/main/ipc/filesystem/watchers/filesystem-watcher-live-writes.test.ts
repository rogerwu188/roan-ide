import { EventEmitter } from 'node:events'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { FsChangedPayload } from '../../../../shared/file-watch/filesystem-change-event'
import { localTools } from '../../../roan/live/local-tools'
import { registerFilesystemWatcherHandlers } from './filesystem-watcher-handlers'
import { closeAllWatchers } from './filesystem-watcher-shutdown'

type Handler = (event: unknown, args: unknown) => unknown
const { handlers, subscribe } = vi.hoisted(() => ({
  handlers: new Map<string, Handler>(),
  subscribe: vi.fn()
}))
vi.mock('electron', () => ({
  ipcMain: { handle: (channel: string, handler: Handler) => handlers.set(channel, handler) }
}))
vi.mock('../watcher-process/parcel-watcher-process', () => ({
  subscribeViaWatcherProcess: subscribe,
  disposeWatcherProcess: () => {},
  setSharedWatcherDeliveryStallListener: () => {}
}))

function windowFor(id: number) {
  const changes: FsChangedPayload[] = []
  const sender = Object.assign(new EventEmitter(), {
    id,
    isDestroyed: () => false,
    send(channel: string, detail: FsChangedPayload) {
      if (channel === 'fs:changed') changes.push(detail)
    }
  })
  return {
    changes,
    sender,
    watch: (worktreePath: string, connectionId?: string) =>
      handlers.get('fs:watchWorktree')!({ sender }, { worktreePath, connectionId }),
    stop: (worktreePath: string) =>
      handlers.get('fs:unwatchWorktree')!({ sender }, { worktreePath, handOver: true })
  }
}

let folder: string
const signal = new AbortController().signal
function tools() {
  return localTools(
    folder,
    {},
    () => {
      throw new Error('Unexpected command')
    },
    () => 'rg',
    signal
  )
}

beforeEach(async () => {
  folder = await mkdtemp(join(tmpdir(), '本机 项目 '))
  subscribe.mockReset()
  registerFilesystemWatcherHandlers()
})

afterEach(async () => {
  vi.useRealTimers()
  await closeAllWatchers()
  await rm(folder, { recursive: true, force: true })
})

it('delivers only committed tool writes to local subscribers even without a native watch', async () => {
  subscribe.mockRejectedValue(new Error('Missing native watcher'))
  const current = windowFor(1)
  const other = windowFor(2)
  expect(await current.watch(folder)).toBe('unavailable')
  await other.watch(folder, 'ssh')
  await other.watch(tmpdir())
  const run = tools()
  const path = join(folder, 'src', 'app.txt')
  await run('Write', { file_path: path, content: 'one' }, signal)
  await run('Edit', { file_path: path, old_string: 'one', new_string: 'two' }, signal)
  await expect(
    run('Edit', { file_path: path, old_string: 'one', new_string: 'three' }, signal)
  ).rejects.toThrow()
  expect(await readFile(path, 'utf8')).toBe('two')
  expect(current.changes).toEqual([
    {
      worktreePath: folder,
      events: [
        { kind: 'create', absolutePath: join(folder, 'src'), isDirectory: true },
        { kind: 'create', absolutePath: path, isDirectory: false }
      ]
    },
    { worktreePath: folder, events: [{ kind: 'update', absolutePath: path, isDirectory: false }] }
  ])
  expect(other.changes).toEqual([])
  current.stop(folder)
  await run('Write', { file_path: path, content: 'four' }, signal)
  await current.watch(folder)
  current.sender.emit('did-navigate')
  await run('Write', { file_path: path, content: 'five' }, signal)
  expect(current.changes).toHaveLength(2)
})

it('merges the native event and the tool write into one pending update on watch handover', async () => {
  const path = join(folder, 'app.txt')
  await writeFile(path, 'one')
  subscribe.mockResolvedValue({ unsubscribe: async () => {} })
  const current = windowFor(3)
  expect(await current.watch(folder)).toBe('watching')
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  await tools()('Edit', { file_path: path, old_string: 'one', new_string: 'two' }, signal)
  subscribe.mock.calls[0][1](null, [{ type: 'update', path }])
  expect(current.stop(folder)).toEqual({
    worktreePath: folder,
    events: [{ kind: 'update', absolutePath: path }]
  })
})
