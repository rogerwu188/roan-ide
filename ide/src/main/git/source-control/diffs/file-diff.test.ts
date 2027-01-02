import { createHash } from 'node:crypto'
import { mkdir, mkdtemp, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, expect, it, vi } from 'vitest'
import { removeTree } from '../../../../shared/file-write/windows-transient-lock-removal'
import { gitExecFileAsync } from '../../command-runner/git-exec-file'
import { getDiff } from './file-diff'
import type * as BlobRead from './git-blob-read'
import { readGitBlobAtIndexPath, readWorkingTreeFile } from './git-blob-read'

vi.mock('./git-blob-read', async (importOriginal) => {
  const actual = await importOriginal<typeof BlobRead>()
  return {
    ...actual,
    readGitBlobAtIndexPath: vi.fn(actual.readGitBlobAtIndexPath),
    readWorkingTreeFile: vi.fn(actual.readWorkingTreeFile)
  }
})

let repo: string | undefined
const realPlatform = process.platform

afterEach(async () => {
  Object.defineProperty(process, 'platform', { value: realPlatform })
  vi.useRealTimers()
  if (repo) {
    await removeTree(repo)
  }
})

it('shows a file untracked by git rm --cached as added in the unstaged diff', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'roan-git-file-diff-'))
  repo = dir
  const git = (args: string[]) => gitExecFileAsync(args, { cwd: dir })
  await git(['init', '-q'])
  await writeFile(join(dir, 'f.txt'), 'line one\n')
  await git(['add', '--', 'f.txt'])
  await commitFixture(git)
  await git(['rm', '-q', '--cached', 'f.txt'])

  expect(await getDiff(dir, 'f.txt', false)).toMatchObject({
    kind: 'text',
    originalContent: '',
    modifiedContent: 'line one\n'
  })
})

it.skipIf(process.platform === 'win32')(
  'refreshes a cached binary diff once config or .gitattributes enables a textconv driver',
  async () => {
    const dir = await mkdtemp(join(tmpdir(), 'roan-git-file-diff-'))
    repo = dir
    const git = (args: string[]) => gitExecFileAsync(args, { cwd: dir })
    await git(['init', '-q'])
    await mkdir(join(dir, 'a', 'b'), { recursive: true })
    await writeFile(join(dir, 'a', 'b', 'data.bin'), 'one\0')
    await git(['add', '--', 'a/b/data.bin'])
    await commitFixture(git)
    await writeFile(join(dir, 'a', 'b', 'data.bin'), 'two\0')
    await git(['add', '--', 'a/b/data.bin'])
    // Age every input past the stamp's racy-write margin so the binary result is cached.
    vi.useFakeTimers({ toFake: ['Date'], now: Date.now() + 60_000 })
    const textconvDiff = { kind: 'text', originalContent: 'one', modifiedContent: 'two' }

    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject({ kind: 'binary' })
    await writeFile(join(dir, 'a', '.gitattributes'), '*.bin diff=nul\n')
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject({ kind: 'binary' })
    await git(['config', 'diff.nul.textconv', "tr -d '\\000' <"])
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject(textconvDiff)

    await writeFile(join(dir, 'a', '.gitattributes'), '')
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject({ kind: 'binary' })
    await writeFile(join(dir, 'a', '.gitattributes'), '*.bin diff=nul\n')
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject(textconvDiff)

    await writeFile(join(dir, 'a', '.gitattributes'), '')
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject({ kind: 'binary' })
    await mkdir(join(dir, '.git', 'info'), { recursive: true })
    await writeFile(join(dir, '.git', 'info', 'attributes'), '*.bin diff=nul\n')
    expect(await getDiff(dir, 'a/b/data.bin', true)).toMatchObject(textconvDiff)
  }
)

it.each([
  ['docs/What is this?.md', 'docs\\What is this\uF03F.md'],
  ['docs/plain.md', 'docs\\plain.md'],
  ['docs\\sub\\What is this?.md', 'docs\\sub\\What is this\uF03F.md'],
  ['docs\\sub\\plain.md', 'docs\\sub\\plain.md']
])('reads %s from a WSL UNC worktree at the name the share lists', async (gitPath, shareTail) => {
  Object.defineProperty(process, 'platform', { value: 'win32' })
  const worktree = String.raw`\\wsl.localhost\Ubuntu\home\u\repo`
  const onShare = `${worktree}\\${shareTail}`
  vi.mocked(readGitBlobAtIndexPath).mockResolvedValueOnce({
    content: 'old\n',
    isBinary: false,
    exists: true
  })
  vi.mocked(readWorkingTreeFile).mockImplementationOnce(async (filePath) => ({
    content: filePath === onShare ? 'old\nnew\n' : '',
    isBinary: false,
    exists: filePath === onShare
  }))

  expect(await getDiff(worktree, gitPath, false)).toMatchObject({
    kind: 'text',
    originalContent: 'old\n',
    modifiedContent: 'old\nnew\n'
  })
})

async function commitFixture(git: (args: string[]) => Promise<unknown>): Promise<void> {
  await git([
    '-c',
    'user.name=Diff Fixture',
    '-c',
    'user.email=fixture@example.invalid',
    '-c',
    'commit.gpgsign=false',
    'commit',
    '-qm',
    'base'
  ])
}

it('only previews cached LFS PDF bytes when their digest matches the stored pointer', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'roan-git-file-diff-'))
  repo = dir
  const git = (args: string[]) => gitExecFileAsync(args, { cwd: dir })
  await git(['init', '-q'])
  const original = Buffer.from('%PDF-1.4\n1 0 obj\n<< /Title (old) >>\nendobj\n%%EOF\n')
  const modified = Buffer.from('%PDF-1.4\n1 0 obj\n<< /Title (new) >>\nendobj\n%%EOF\n')
  const oid = createHash('sha256').update(original).digest('hex')
  const pointer = `version https://git-lfs.github.com/spec/v1\noid sha256:${oid}\nsize ${original.length}\n`
  const path = join(dir, 'report.pdf')
  await writeFile(path, pointer)
  await git(['add', '--', 'report.pdf'])
  await commitFixture(git)
  await writeFile(path, modified)

  const folder = join(dir, '.git', 'lfs', 'objects', oid.slice(0, 2), oid.slice(2, 4))
  await mkdir(folder, { recursive: true })
  await writeFile(join(folder, oid), modified)
  expect(await getDiff(dir, 'report.pdf', false)).toMatchObject({
    kind: 'binary',
    mimeType: 'application/pdf',
    originalContent: '',
    modifiedContent: modified.toString('base64')
  })
  await writeFile(join(folder, oid), original)
  const full = await getDiff(dir, 'report.pdf', false)
  expect(full).toMatchObject({
    kind: 'binary',
    mimeType: 'application/pdf',
    originalContent: original.toString('base64'),
    modifiedContent: modified.toString('base64')
  })
})

it('keeps an unstaged link read-only even when its destination is missing', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'roan-link-diff-'))
  repo = dir
  const git = (args: string[]) => gitExecFileAsync(args, { cwd: dir })
  await git(['init', '-q'])
  const fs = await import('node:fs/promises')
  const link = join(dir, 'guide.md')
  await fs.symlink('first.md', link)
  await git(['add', '--', 'guide.md'])
  await fs.unlink(link)
  await fs.symlink('next.md', link)
  expect(await getDiff(dir, 'guide.md', false)).toMatchObject({
    kind: 'text',
    originalContent: 'first.md',
    modifiedContent: 'next.md',
    modifiedIsSymlink: true
  })
})
