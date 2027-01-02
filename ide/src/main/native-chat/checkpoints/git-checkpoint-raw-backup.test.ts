import { mkdir, mkdtemp, readFile, rm, symlink, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { afterEach, expect, it, vi } from 'vitest'
import { RawWorkspaceBackup } from './git-checkpoint-raw-backup'

const roots: string[] = []

afterEach(async () => {
  vi.restoreAllMocks()
  for (const root of roots.splice(0)) {
    await rm(root, { recursive: true, force: true })
  }
})

it('stamps the rewind start with the filesystem clock, not Date.now()', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'roan-raw-backup-'))
  roots.push(root)
  const workspace = path.join(root, 'workspace')
  await mkdir(workspace)
  await writeFile(path.join(workspace, 'before.txt'), 'before')
  await writeFile(path.join(workspace, 'after.txt'), 'after')
  const editedAfterStart = new Date(Date.now() + 60_000)
  await utimes(path.join(workspace, 'after.txt'), editedAfterStart, editedAfterStart)
  // A system clock that lags the filesystem clock, as Date.now() does against NTFS file times.
  vi.spyOn(Date, 'now').mockReturnValue(Date.now() - 1_000)

  const backup = await RawWorkspaceBackup.create(path.join(root, 'backups'), 'op')

  await expect(backup.moveOutPath(workspace, 'before.txt')).resolves.toBe('moved')
  await expect(backup.moveOutPath(workspace, 'after.txt')).rejects.toThrow(
    'Untracked file was modified after rewind started: after.txt'
  )
})

it('keeps nested worktrees and refuses to roll back into a redirected directory', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'roan-raw-backup-'))
  roots.push(root)
  const workspace = path.join(root, 'workspace')
  const nested = path.join(workspace, 'branch')
  await mkdir(nested, { recursive: true })
  await writeFile(path.join(nested, '.git'), 'gitdir: ../other')
  await writeFile(path.join(nested, 'file'), 'untouched')
  await mkdir(path.join(workspace, 'original'))
  const original = path.join(workspace, 'original', 'draft.txt')
  await writeFile(original, 'precious')
  const backup = await RawWorkspaceBackup.create(root, 'op')
  await expect(backup.moveOutPath(workspace, 'branch')).rejects.toThrow(/nested Git/)
  await expect(backup.capturePath(workspace, 'branch/file')).rejects.toThrow(/nested Git/)
  await backup.moveOutPath(workspace, 'original/draft.txt')
  await rm(path.dirname(original), { recursive: true })
  await symlink(nested, path.dirname(original), 'junction')
  expect((await backup.rollback()).failed).toBe(1)
  await expect(readFile(path.join(nested, 'draft.txt'))).rejects.toMatchObject({ code: 'ENOENT' })
  const manifest = JSON.parse(await readFile(path.join(backup.backupDir, 'manifest.json'), 'utf8'))
  expect(manifest[0].originalPath).toBe(original)
  expect(await readFile(path.join(backup.backupDir, 'files.txt'), 'utf8')).toContain(original)
  expect(await readFile(path.join(backup.backupDir, manifest[0].backup), 'utf8')).toBe('precious')
})

it('puts a deleted original back without replacing a concurrent new file', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'roan-raw-backup-'))
  roots.push(root)
  const workspace = path.join(root, 'workspace')
  await mkdir(workspace)
  const file = path.join(workspace, 'notes')
  await writeFile(file, 'original')
  const backup = await RawWorkspaceBackup.create(root, 'op')
  await backup.capturePath(workspace, 'notes')
  await rm(file)
  expect((await backup.rollback()).failed).toBe(0)
  expect(await readFile(file, 'utf8')).toBe('original')
  await writeFile(file, 'concurrent')
  expect((await backup.rollback()).failed).toBe(1)
  expect(await readFile(file, 'utf8')).toBe('concurrent')
})
