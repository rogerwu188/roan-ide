import { mkdtemp, mkdir, symlink, writeFile, readFile, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { expect, it } from 'vitest'
import { LiveWorktree } from './worktree'

it('resolves the selected folder alias but never follows links under it', async () => {
  const base = await mkdtemp(join(tmpdir(), 'local-folder-'))
  try {
    const actual = join(base, '本机 项目')
    const folder = join(base, '打开的 目录')
    const outside = join(base, 'private')
    await mkdir(actual)
    await mkdir(outside)
    await symlink(actual, folder, 'junction')
    await symlink(outside, join(actual, 'link'), 'junction')
    const tree = new LiveWorktree(folder)
    const file = join(folder, '文 件.txt')
    await writeFile(file, 'one')
    expect(await tree.read(file)).toBe('one')
    expect(await tree.list({})).toContain('文 件.txt')
    const signal = new AbortController().signal
    await tree.write('Edit', { file_path: file, old_string: 'one', new_string: 'two' }, signal)
    expect(await readFile(join(actual, '文 件.txt'), 'utf8')).toBe('two')
    await expect(tree.path(join(folder, 'link', 'secret'), true)).rejects.toThrow()
    await expect(tree.path(join(outside, 'secret'), true)).rejects.toThrow()
  } finally {
    await rm(base, { recursive: true, force: true })
  }
})
