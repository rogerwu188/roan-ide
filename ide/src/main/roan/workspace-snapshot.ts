import { randomUUID } from 'node:crypto'
import { copyFile, mkdtemp, readFile, rm, stat } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { runProcess } from '@roan/process-host'

/** Sends a worktree to the pool as a git bundle, and writes the result back as uncommitted changes. */

export const WORKSPACE_REF = 'refs/roan/workspace'
const TIMEOUT_MS = 5 * 60_000
export const SHA = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/

export type WorkspaceErrorCode =
  | 'NOT_GIT'
  | 'TOO_LARGE'
  | 'SNAPSHOT_FAILED'
  | 'BAD_RESULT'
  | 'APPLY_FAILED'

export class WorkspaceTransferError extends Error {
  constructor(
    readonly code: WorkspaceErrorCode,
    detail = ''
  ) {
    super(detail ? `${code}: ${detail}` : code)
  }
}

export type WorkspaceBundle = { head: string; branch: string; bytes: Uint8Array<ArrayBuffer> }

type ProcessResult = Awaited<ReturnType<typeof runProcess>>
type GitOptions = {
  index?: string
  input?: string
  bytes?: boolean
  identity?: Record<string, string>
}
/** Only for a user who has not set a name and email in Git. */
const FALLBACK_IDENTITY = {
  GIT_AUTHOR_NAME: 'ROAN IDE',
  GIT_AUTHOR_EMAIL: 'ide@roan.invalid',
  GIT_COMMITTER_NAME: 'ROAN IDE',
  GIT_COMMITTER_EMAIL: 'ide@roan.invalid'
}

export async function tryGit(
  cwd: string,
  args: string[],
  { index, input, bytes, identity }: GitOptions = {}
): Promise<ProcessResult> {
  const env: NodeJS.ProcessEnv = { ...process.env, GIT_TERMINAL_PROMPT: '0', LC_ALL: 'C' }
  for (const name of [
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_COMMON_DIR',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_NAMESPACE',
    'GIT_PREFIX'
  ]) {
    delete env[name]
  }
  if (index) {
    env.GIT_INDEX_FILE = index
  }
  Object.assign(env, identity)
  return runProcess({
    program: 'git',
    // The user's hooks and file watcher must not run for our internal snapshot.
    args: [
      '-C',
      cwd,
      '-c',
      'core.hooksPath=/dev/null',
      '-c',
      'core.fsmonitor=false',
      '-c',
      'core.quotePath=false',
      ...args
    ],
    timeoutMs: TIMEOUT_MS,
    maxOutputBytes: 256 * 1024 * 1024,
    killOnOutputLimit: true,
    captureStdoutAsBytes: bytes,
    input,
    env
  })
}

export function succeeded(result: ProcessResult): boolean {
  return result.code === 0 && !result.timedOut && !result.outputTruncated
}

export async function git(
  code: WorkspaceErrorCode,
  cwd: string,
  args: string[],
  options?: GitOptions
): Promise<string> {
  const result = await tryGit(cwd, args, options)
  if (!succeeded(result)) {
    throw new WorkspaceTransferError(code, `git ${args[0]}: ${result.stderr.trim().slice(0, 400)}`)
  }
  return result.stdout
}

export type Repo = { top: string; gitDir: string; commonDir: string }

export async function openRepo(cwd: string): Promise<Repo> {
  const found = await tryGit(cwd, [
    'rev-parse',
    '--path-format=absolute',
    '--show-toplevel',
    '--absolute-git-dir',
    '--git-common-dir'
  ]).catch(() => null)
  const [top, gitDir, commonDir] = found?.stdout.split(/\r?\n/) ?? []
  if (!found || !succeeded(found) || !top || !gitDir || !commonDir) {
    throw new WorkspaceTransferError('NOT_GIT')
  }
  return { top, gitDir, commonDir }
}

/** Throws NOT_GIT unless the folder is inside a Git work tree. */
export async function assertWorkspace(cwd: string): Promise<void> {
  await openRepo(cwd)
}

const queues = new Map<string, Promise<unknown>>()

/** Worktrees of one repository share these refs, so their transfers take turns. */
export async function exclusive<T>(repo: Repo, work: () => Promise<T>): Promise<T> {
  const previous = queues.get(repo.commonDir) ?? Promise.resolve()
  const run = previous.then(work, work)
  const settled = run.catch(() => undefined)
  queues.set(repo.commonDir, settled)
  try {
    return await run
  } finally {
    if (queues.get(repo.commonDir) === settled) {
      queues.delete(repo.commonDir)
    }
  }
}

export async function withTemp<T>(work: (dir: string) => Promise<T>): Promise<T> {
  const dir = await mkdtemp(join(tmpdir(), 'roan-workspace-'))
  try {
    return await work(dir)
  } finally {
    await rm(dir, { recursive: true, force: true }).catch(() => undefined)
  }
}

/** The worktree as a tree object: tracked, changed and untracked files, without ignored ones. */
export async function worktreeTree(repo: Repo, temp: string): Promise<string> {
  const index = join(temp, `index-${randomUUID()}`)
  // Starting from the user's index keeps files that are tracked although ignored.
  await copyFile(join(repo.gitDir, 'index'), index).catch((error: NodeJS.ErrnoException) => {
    if (error.code !== 'ENOENT') {
      throw error
    }
  })
  await git('SNAPSHOT_FAILED', repo.top, ['add', '-A', '--', '.'], { index })
  return (await git('SNAPSHOT_FAILED', repo.top, ['write-tree'], { index })).trim()
}

/** The pool gives its result the author of this commit, so it carries the user's own Git identity. */
async function commitSnapshot(top: string, tree: string, parent?: string): Promise<string> {
  const args = ['commit-tree', tree, ...(parent ? ['-p', parent] : []), '-m', 'ROAN IDE workspace']
  // Without this setting Git would make up an address from the computer's name.
  const own = await tryGit(top, ['-c', 'user.useConfigOnly=true', ...args])
  return (
    succeeded(own)
      ? own.stdout
      : await git('SNAPSHOT_FAILED', top, args, { identity: FALLBACK_IDENTITY })
  ).trim()
}

async function isShallow(top: string): Promise<boolean> {
  const answer = await git('SNAPSHOT_FAILED', top, ['rev-parse', '--is-shallow-repository'])
  return answer.trim() === 'true'
}

/** Fetches the history a shallow clone lacks. Returns false when it is still incomplete. */
async function completeHistory(top: string, remote: string): Promise<boolean> {
  if (!(await isShallow(top))) {
    return true
  }
  await tryGit(top, [
    'fetch',
    '--quiet',
    '--unshallow',
    '--no-tags',
    '--no-write-fetch-head',
    remote
  ])
  return !(await isShallow(top))
}

/** `sharedRemote` says the site can fetch from `remote`. Otherwise the bundle carries all history. */
export async function createWorkspaceBundle(
  cwd: string,
  options: { remote?: string; sharedRemote?: boolean; maxBytes: number }
): Promise<WorkspaceBundle> {
  const repo = await openRepo(cwd)
  return exclusive(repo, () =>
    withTemp(async (temp) => {
      const { top } = repo
      const tree = await worktreeTree(repo, temp)
      const parent = await tryGit(top, ['rev-parse', '--verify', '--quiet', 'HEAD^{commit}'])
      // A bundle with missing history can't be opened, so then only the current files are sent.
      const complete = await completeHistory(top, options.remote ?? 'origin')
      const head = await commitSnapshot(
        top,
        tree,
        complete && succeeded(parent) ? parent.stdout.trim() : undefined
      )
      await git('SNAPSHOT_FAILED', top, ['update-ref', WORKSPACE_REF, head])
      const file = join(temp, 'workspace.bundle')
      await git('SNAPSHOT_FAILED', top, [
        '-c',
        'pack.compression=6',
        'bundle',
        'create',
        '--quiet',
        file,
        WORKSPACE_REF,
        ...(options.remote && options.sharedRemote ? ['--not', `--remotes=${options.remote}`] : [])
      ])
      if ((await stat(file)).size > options.maxBytes) {
        throw new WorkspaceTransferError('TOO_LARGE')
      }
      const branch = await tryGit(top, ['symbolic-ref', '--quiet', '--short', 'HEAD'])
      return {
        head,
        branch: succeeded(branch) ? branch.stdout.trim() : 'main',
        bytes: new Uint8Array(await readFile(file))
      }
    })
  )
}
