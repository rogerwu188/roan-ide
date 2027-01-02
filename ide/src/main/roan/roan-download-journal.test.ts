import { createHash } from 'node:crypto'
import { lstat, mkdtemp, readFile, readdir, rm, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, win32 } from 'node:path'
import { afterEach, expect, it, vi } from 'vitest'
import { DownloadJournal, fileIdentity, partPath } from './roan-download-journal'
import { downloadName, downloadTo } from './roan-attachment-download'

const scope = {
  expectedOwner: 'owner',
  project: 'example',
  taskId: 'task',
  id: 'a_0123456789abcdef'
}
const nonce = '0123456789abcdef01234567'
const dirs: string[] = []

afterEach(async () => {
  vi.unstubAllGlobals()
  for (const dir of dirs.splice(0)) {
    await rm(dir, { recursive: true, force: true })
  }
})

it('keeps Windows parts next to the target on a drive or UNC share and rejects ambiguous paths', () => {
  expect(partPath('C:\\下载 1\\样片.zip', nonce, win32)).toBe(
    'C:\\下载 1\\.roan-0123456789abcdef01234567.part'
  )
  expect(partPath('\\\\server\\share\\files\\sample.zip', nonce, win32)).toBe(
    '\\\\server\\share\\files\\.roan-0123456789abcdef01234567.part'
  )
  for (const path of ['C:report', '\\report', 'D:\\out\\..\\report', 'D:\\out\\report:stream']) {
    expect(() => partPath(path, nonce, win32)).toThrow()
  }
  expect(() => partPath('D:\\out\\sample', '..\\file', win32)).toThrow()
  expect(downloadName('COM1.zip')).toBe('_COM1.zip')
})

it('restores disjoint ranges by account, preserves old recorded parts and sweeps only old orphans', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'roan-resume-'))
  dirs.push(dir)
  const target = join(dir, 'output.bin')
  const temp = partPath(target, nonce)
  const block = 256 * 1024
  const bytes = Buffer.concat([1, 2, 3, 4].map((value) => Buffer.alloc(block, value)))
  const sha256 = createHash('sha256').update(bytes).digest('hex')
  const partial = Buffer.from(bytes)
  partial.fill(0, block, block * 2)
  partial.fill(0, block * 3)
  await writeFile(temp, partial, { mode: 0o600 })
  const first = new DownloadJournal(dir, dir)
  const identity = fileIdentity(await lstat(temp, { bigint: true }))
  await first.run(scope, async (job) => {
    await job.save({
      target,
      nonce,
      identity,
      name: 'output.bin',
      size: bytes.length,
      sha256,
      completed: [0, block * 2]
    })
    return { ok: false }
  })
  const orphan = partPath(target, 'a'.repeat(24))
  const recent = partPath(target, 'b'.repeat(24))
  const other = join(dir, '.roan-personal.part')
  const old = new Date(Date.now() - 8 * 86400000)
  for (const path of [orphan, recent, other]) {
    await writeFile(path, 'other', { mode: 0o600 })
  }
  for (const path of [temp, orphan, other]) {
    await utimes(path, old, old)
  }
  const next = new DownloadJournal(dir, dir)
  expect(await next.pending({ ...scope, expectedOwner: 'another' })).toEqual([])
  expect(await next.pending(scope)).toEqual([
    { id: scope.id, name: 'output.bin', size: bytes.length, sha256 }
  ])
  expect(await readdir(dir)).not.toContain('.roan-aaaaaaaaaaaaaaaaaaaaaaaa.part')
  const ranges: string[] = []
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    const range = new Headers(init.headers).get('Range')!
    ranges.push(range)
    const [, start, end] = /^bytes=(\d+)-(\d+)$/.exec(range)!.map(Number)
    return new Response(bytes.subarray(start, end + 1), {
      status: 206,
      headers: { 'Content-Range': `bytes ${start}-${end}/1048576` }
    })
  })
  const result = await next.run(scope, (job) =>
    downloadTo(
      { url: 'https://store.invalid/file', size: bytes.length, sha256 },
      target,
      async () => true,
      job
    )
  )
  expect(result.ok).toBe(true)
  expect(ranges.sort()).toEqual(['bytes=262144-524287', 'bytes=786432-1048575'])
  expect((await readFile(target)).equals(bytes)).toBe(true)
  expect(await next.pending(scope)).toEqual([])
  expect(await readdir(dir)).not.toContain('.roan-0123456789abcdef01234567.part')
  expect(await readFile(other, 'utf8')).toBe('other')
  expect(await readFile(recent, 'utf8')).toBe('other')
})
