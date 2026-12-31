import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  RESULT_REF,
  WORKSPACE_REF,
  applyWorkspaceResult,
  createWorkspaceBundle
} from './workspace-transfer'

const MAX = 64 * 1024 * 1024
let root: string
let local: string
let pool: string

function git(cwd: string, ...args: string[]): string {
  return execFileSync('git', ['-C', cwd, '-c', 'core.quotePath=false', ...args], {
    encoding: 'utf8',
    env: {
      ...process.env,
      GIT_CONFIG_GLOBAL: join(root, 'no-config'),
      GIT_AUTHOR_NAME: 'Test',
      GIT_AUTHOR_EMAIL: 'test@example.invalid',
      GIT_COMMITTER_NAME: 'Test',
      GIT_COMMITTER_EMAIL: 'test@example.invalid'
    }
  })
}

function put(dir: string, path: string, content: string | Buffer): void {
  mkdirSync(join(dir, path, '..'), { recursive: true })
  writeFileSync(join(dir, path), content)
}

function read(dir: string, path: string): string {
  return readFileSync(join(dir, path), 'utf8')
}

/** Stands in for the pool: checks out the bundle, runs `edit`, and bundles the result. */
async function runInPool(edit: (dir: string) => void) {
  const sent = await createWorkspaceBundle(local, { maxBytes: MAX })
  rmSync(pool, { recursive: true, force: true })
  git(root, 'init', '-q', pool)
  const file = join(root, 'sent.bundle')
  writeFileSync(file, sent.bytes)
  git(pool, 'fetch', '-q', file, WORKSPACE_REF)
  git(pool, 'checkout', '-q', 'FETCH_HEAD')
  edit(pool)
  git(pool, 'add', '-A')
  git(pool, 'commit', '-q', '-m', 'result')
  git(pool, 'update-ref', RESULT_REF, 'HEAD')
  const back = join(root, 'result.bundle')
  git(pool, 'bundle', 'create', '-q', back, RESULT_REF, `^${sent.head}`)
  return {
    result: { base: sent.head, head: git(pool, 'rev-parse', 'HEAD').trim() },
    bytes: new Uint8Array(readFileSync(back))
  }
}

/** Opens a bundle in an empty repository, as the pool does, and lists its commits. */
function historyOf(bytes: Uint8Array): string[] {
  rmSync(pool, { recursive: true, force: true })
  git(root, 'init', '-q', pool)
  const file = join(root, 'sent.bundle')
  writeFileSync(file, bytes)
  git(pool, 'fetch', '-q', file, `${WORKSPACE_REF}:refs/heads/sent`)
  return git(pool, 'log', '--format=%s', 'refs/heads/sent').trim().split('\n')
}

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'roan-transfer-test-'))
  local = join(root, 'local')
  pool = join(root, 'pool')
  git(root, 'init', '-q', '-b', 'main', local)
})

afterEach(() => rmSync(root, { recursive: true, force: true }))

describe('workspace transfer', () => {
  it('round trips a new repository without commits', async () => {
    put(local, 'README.md', 'hello\n')
    const { result, bytes } = await runInPool((dir) => put(dir, 'src/app.js', 'run()\n'))

    expect(await applyWorkspaceResult(local, 'a', result, bytes)).toEqual({
      files: 1,
      conflicts: []
    })
    expect(read(local, 'src/app.js')).toBe('run()\n')
    expect(git(local, 'status', '--porcelain', '-uall')).toBe('?? README.md\n?? src/app.js\n')
  })

  it('sends untracked, binary and non-ASCII files but not ignored ones', async () => {
    const binary = Buffer.from([0, 255, 13, 10, 0, 128])
    put(local, '.gitignore', 'secret.txt\n')
    put(local, 'secret.txt', 'no')
    put(local, '说明 文档.md', '你好\n')
    put(local, 'logo.bin', binary)
    let seen: string[] = []
    let received = Buffer.alloc(0)
    const changed = Buffer.from([1, 0, 254, 10])
    const { result, bytes } = await runInPool((dir) => {
      seen = git(dir, 'ls-files').trim().split('\n')
      received = readFileSync(join(dir, 'logo.bin'))
      put(dir, 'logo.bin', changed)
      put(dir, '目录/新文件.txt', '完成\n')
    })

    expect(seen).toEqual(['.gitignore', 'logo.bin', '说明 文档.md'])
    expect(received.equals(binary)).toBe(true)
    await applyWorkspaceResult(local, 'a', result, bytes)
    expect(readFileSync(join(local, 'logo.bin')).equals(changed)).toBe(true)
    expect(read(local, '目录/新文件.txt')).toBe('完成\n')
  })

  it('leaves the index, branch and commits alone', async () => {
    put(local, 'staged.txt', 'one\n')
    put(local, 'gone.txt', 'old\n')
    git(local, 'add', '-A')
    git(local, 'commit', '-q', '-m', 'first')
    put(local, 'staged.txt', 'two\n')
    git(local, 'add', 'staged.txt')
    put(local, 'staged.txt', 'three\n')
    const state = () => [
      git(local, 'ls-files', '--stage'),
      git(local, 'rev-parse', 'HEAD'),
      git(local, 'symbolic-ref', 'HEAD'),
      git(local, 'branch', '--list')
    ]
    const before = state()
    const { result, bytes } = await runInPool((dir) => {
      put(dir, 'staged.txt', 'four\n')
      rmSync(join(dir, 'gone.txt'))
    })
    await applyWorkspaceResult(local, 'a', result, bytes)

    expect(state()).toEqual(before)
    expect(read(local, 'staged.txt')).toBe('four\n')
    expect(existsSync(join(local, 'gone.txt'))).toBe(false)
  })

  it('leaves out commits the remote already has', async () => {
    put(local, 'a.txt', 'a\n')
    git(local, 'add', '-A')
    git(local, 'commit', '-q', '-m', 'first')
    git(local, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    const { bytes, branch } = await createWorkspaceBundle(local, {
      remote: 'origin',
      sharedRemote: true,
      maxBytes: MAX
    })
    const file = join(root, 'thin.bundle')
    writeFileSync(file, bytes)

    expect(branch).toBe('main')
    expect(git(local, 'bundle', 'verify', file)).toContain(git(local, 'rev-parse', 'HEAD').trim())
  })

  it('sends all history when the site cannot fetch from the remote', async () => {
    put(local, 'a.txt', 'a\n')
    git(local, 'add', '-A')
    git(local, 'commit', '-q', '-m', 'first')
    git(local, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    const { bytes } = await createWorkspaceBundle(local, { remote: 'origin', maxBytes: MAX })

    expect(historyOf(bytes)).toEqual(['ROAN IDE workspace', 'first'])
  })

  it('completes a shallow clone, or sends only its files when the remote is gone', async () => {
    for (const text of ['one', 'two']) {
      put(local, 'a.txt', text)
      git(local, 'add', '-A')
      git(local, 'commit', '-q', '-m', text)
    }
    const source = local
    for (const name of ['shallow', 'offline']) {
      local = join(root, name)
      git(root, 'clone', '-q', '--depth=1', `file://${source}`, local)
    }
    const send = (dir: string) => createWorkspaceBundle(dir, { remote: 'origin', maxBytes: MAX })
    const complete = await send(join(root, 'shallow'))
    rmSync(source, { recursive: true, force: true })
    const offline = await send(join(root, 'offline'))

    expect(historyOf(complete.bytes)).toEqual(['ROAN IDE workspace', 'two', 'one'])
    expect(historyOf(offline.bytes)).toEqual(['ROAN IDE workspace'])
  })

  it('uses the Git identity of the user, and names a detached branch', async () => {
    put(local, 'a.txt', 'a\n')
    git(local, 'add', '-A')
    git(local, 'commit', '-q', '-m', 'first')
    git(local, 'checkout', '-q', '--detach')
    git(local, 'config', 'user.name', '小明')
    git(local, 'config', 'user.email', 'ming@example.invalid')
    const { head, branch } = await createWorkspaceBundle(local, { maxBytes: MAX })

    expect(git(local, 'log', '-1', '--format=%an %ae', head).trim()).toBe(
      '小明 ming@example.invalid'
    )
    expect(branch).toBe('main')
  })

  it('applies one result only once, even after a later message', async () => {
    put(local, 'a.txt', 'a\n')
    const { result, bytes } = await runInPool((dir) => put(dir, 'a.txt', 'pool\n'))
    put(local, 'other.txt', 'later\n')
    await createWorkspaceBundle(local, { maxBytes: MAX })
    const first = await applyWorkspaceResult(local, 'a', result, bytes)
    put(local, 'a.txt', 'my edit\n')

    expect(await applyWorkspaceResult(local, 'a', result, bytes)).toEqual(first)
    expect(read(local, 'a.txt')).toBe('my edit\n')
  })

  it('keeps local edits and saves the result next to them', async () => {
    put(local, '.gitignore', '*.env\n')
    put(local, 'a.txt', 'a\n')
    put(local, 'b.txt', 'b\n')
    put(local, 'c.txt', 'c\n')
    const { result, bytes } = await runInPool((dir) => {
      put(dir, 'a.txt', 'pool\n')
      put(dir, 'b.txt', 'pool\n')
      rmSync(join(dir, 'c.txt'))
      put(dir, 'local.env', 'pool\n')
      git(dir, 'add', '-f', 'local.env')
    })
    put(local, 'a.txt', 'mine\n')
    put(local, 'c.txt', 'mine\n')
    put(local, 'local.env', 'mine\n')
    const applied = await applyWorkspaceResult(local, 'a', result, bytes)

    expect(applied.files).toBe(1)
    expect(applied.conflicts.sort((x, y) => x.path.localeCompare(y.path))).toEqual([
      { path: 'a.txt', copy: 'a.txt.roan' },
      { path: 'c.txt', copy: null },
      { path: 'local.env', copy: 'local.env.roan' }
    ])
    expect(
      ['a.txt', 'a.txt.roan', 'b.txt', 'c.txt', 'local.env'].map((f) => read(local, f))
    ).toEqual(['mine\n', 'pool\n', 'pool\n', 'mine\n', 'mine\n'])
  })
})
