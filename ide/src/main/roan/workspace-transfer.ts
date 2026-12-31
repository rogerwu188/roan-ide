import { randomUUID } from 'node:crypto'
import type { Stats } from 'node:fs'
import { lstat, mkdir, readFile, rename, rmdir, unlink, writeFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import type { RoanWorkspaceApplied, RoanWorkspaceConflict } from '../../shared/roan/types'
import {
  SHA,
  WorkspaceTransferError,
  tryGit,
  succeeded,
  git,
  type Repo,
  openRepo,
  exclusive,
  withTemp,
  worktreeTree
} from './workspace-snapshot'
export {
  WORKSPACE_REF,
  type WorkspaceErrorCode,
  WorkspaceTransferError,
  type WorkspaceBundle,
  assertWorkspace,
  createWorkspaceBundle
} from './workspace-snapshot'

export const RESULT_REF = 'refs/roan/result'
const APPLY_BASE_REF = 'refs/roan/apply-base'
const APPLIED_FILE = 'roan-applied.json'
const MAX_APPLIED = 200
const GITLINK = '160000'

type Entry = { mode: string; sha: string }
type Change = { path: string; before: Entry | null; after: Entry | null }

async function changes(cwd: string, from: string, to: string): Promise<Map<string, Change>> {
  const raw = await git('APPLY_FAILED', cwd, ['diff-tree', '-r', '-z', '--no-renames', from, to])
  const fields = raw.split('\0')
  const found = new Map<string, Change>()
  for (let i = 0; i + 1 < fields.length; i += 2) {
    const [oldMode, mode, oldSha, sha] = fields[i].slice(1).split(' ')
    const path = fields[i + 1]
    const entry = (m: string, s: string): Entry | null =>
      /^0+$/.test(s) ? null : { mode: m, sha: s }
    found.set(path, { path, before: entry(oldMode, oldSha), after: entry(mode, sha) })
  }
  return found
}

function sameEntry(a: Entry | null, b: Entry | null): boolean {
  return a?.sha === b?.sha && a?.mode === b?.mode
}

async function present(path: string): Promise<Stats | null> {
  try {
    return await lstat(path)
  } catch (error) {
    if (['ENOENT', 'ENOTDIR'].includes((error as NodeJS.ErrnoException).code ?? '')) {
      return null
    }
    throw error
  }
}

/** The first parent of `path` that is not a real folder. Links are never followed out of the worktree. */
async function blockedParent(top: string, path: string): Promise<string | null> {
  const parts = path.split('/')
  for (let i = 1; i < parts.length; i++) {
    const parent = parts.slice(0, i).join('/')
    const found = await present(join(top, parent))
    if (!found) {
      return null
    }
    if (!found.isDirectory()) {
      return parent
    }
  }
  return null
}

/** Puts the result's version next to the local file, without replacing anything already there. */
async function saveCopy(top: string, head: string, path: string): Promise<string> {
  const content = await tryGit(top, ['cat-file', '--filters', `${head}:${path}`], { bytes: true })
  if (!succeeded(content) || !content.stdoutBytes) {
    throw new WorkspaceTransferError('APPLY_FAILED', 'git cat-file')
  }
  const blocked = await blockedParent(top, path)
  const base = blocked ? `${blocked}.roan${path.slice(blocked.length)}` : `${path}.roan`
  for (let n = 1; n < 1000; n++) {
    const copy = n === 1 ? base : `${base}.${n}`
    if (await blockedParent(top, copy)) {
      continue
    }
    const target = join(top, copy)
    await mkdir(dirname(target), { recursive: true })
    try {
      await writeFile(target, content.stdoutBytes, { flag: 'wx' })
      return copy
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') {
        throw error
      }
      const existing = await present(target)
      if (existing?.isFile() && (await readFile(target)).equals(content.stdoutBytes)) {
        return copy
      }
    }
  }
  throw new WorkspaceTransferError('APPLY_FAILED', 'no free name for the copy')
}

async function removeFile(top: string, path: string): Promise<void> {
  await unlink(join(top, path))
  for (let dir = dirname(path); dir !== '.'; dir = dirname(dir)) {
    try {
      await rmdir(join(top, dir))
    } catch {
      return
    }
  }
}

type AppliedRecord = Record<string, RoanWorkspaceApplied>

async function readApplied(file: string): Promise<AppliedRecord> {
  let text: string
  try {
    text = await readFile(file, 'utf8')
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
      return {}
    }
    throw error
  }
  // An unreadable record must not let an old result be written twice.
  return JSON.parse(text) as AppliedRecord
}

async function writeApplied(file: string, record: AppliedRecord): Promise<void> {
  const temp = `${file}.${randomUUID()}`
  const recent = Object.fromEntries(Object.entries(record).slice(-MAX_APPLIED))
  await writeFile(temp, JSON.stringify(recent), { mode: 0o600 })
  await rename(temp, file)
}

/** What an earlier call with this `id` did, or null. */
export async function appliedWorkspaceResult(
  cwd: string,
  id: string
): Promise<RoanWorkspaceApplied | null> {
  const repo = await openRepo(cwd)
  return (await readApplied(join(repo.gitDir, APPLIED_FILE)))[id] ?? null
}

/** Writes the result into the worktree once per `id`. The index, branch and commits stay as they are. */
export async function applyWorkspaceResult(
  cwd: string,
  id: string,
  result: { base: string; head: string },
  bytes: Uint8Array,
  isCurrent?: () => Promise<boolean>
): Promise<RoanWorkspaceApplied> {
  const { base, head } = result
  if (!SHA.test(base) || !SHA.test(head)) {
    throw new WorkspaceTransferError('BAD_RESULT', 'commit id')
  }
  const repo = await openRepo(cwd)
  return exclusive(repo, async () => {
    const recordFile = join(repo.gitDir, APPLIED_FILE)
    const record = await readApplied(recordFile)
    if (record[id]) {
      return record[id]
    }
    const applied = await withTemp((temp) => applyOnce(repo, temp, base, head, bytes, isCurrent))
    await writeApplied(recordFile, { ...record, [id]: applied })
    return applied
  })
}

async function applyOnce(
  repo: Repo,
  temp: string,
  base: string,
  head: string,
  bytes: Uint8Array,
  isCurrent?: () => Promise<boolean>
): Promise<RoanWorkspaceApplied> {
  const { top } = repo
  const file = join(temp, 'result.bundle')
  await writeFile(file, bytes)
  // Git accepts a bundle only when its base is reachable, and a later message may have moved our ref.
  await git('BAD_RESULT', top, ['update-ref', APPLY_BASE_REF, base])
  try {
    const refs = await git('BAD_RESULT', top, ['bundle', 'unbundle', file, RESULT_REF])
    if (!refs.split(/\r?\n/).includes(`${head} ${RESULT_REF}`)) {
      throw new WorkspaceTransferError('BAD_RESULT', 'result ref')
    }
  } finally {
    await tryGit(top, ['update-ref', '-d', APPLY_BASE_REF])
  }
  // Reading the tree also rejects unsafe paths such as ".git" or "..".
  const index = join(temp, 'result-index')
  await git('BAD_RESULT', top, ['read-tree', head], { index })

  const incoming = await changes(top, base, head)
  const local = await changes(top, base, await worktreeTree(repo, temp))
  const writes: string[] = []
  const deletes: string[] = []
  const clashes: Change[] = []
  for (const change of incoming.values()) {
    const { path, before, after } = change
    const mine = local.get(path)
    if (mine && sameEntry(mine.after, after)) {
      continue
    }
    if (mine || before?.mode === GITLINK || after?.mode === GITLINK) {
      clashes.push(change)
    } else if (after) {
      writes.push(path)
    } else {
      deletes.push(path)
    }
  }

  if (isCurrent && !(await isCurrent())) {
    throw new WorkspaceTransferError('APPLY_FAILED', 'Account changed')
  }
  for (const path of deletes) {
    await removeFile(top, path)
  }
  const ready: string[] = []
  for (const path of writes) {
    const change = incoming.get(path)!
    const onDisk = await present(join(top, path))
    // An ignored local file, a folder or a link in the way is not part of the snapshot comparison.
    if ((await blockedParent(top, path)) || (onDisk && (!change.before || onDisk.isDirectory()))) {
      clashes.push(change)
    } else {
      ready.push(path)
    }
  }
  if (ready.length) {
    await git('APPLY_FAILED', top, ['checkout-index', '--force', '-z', '--stdin'], {
      index,
      input: `${ready.join('\0')}\0`
    })
  }
  const conflicts: RoanWorkspaceConflict[] = []
  for (const { path, after } of clashes) {
    const copy = after && after.mode !== GITLINK ? await saveCopy(top, head, path) : null
    conflicts.push({ path, copy })
  }
  return { files: ready.length + deletes.length, conflicts }
}
