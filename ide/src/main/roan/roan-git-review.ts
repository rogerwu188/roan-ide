import { repositoryId } from '../../shared/roan/task-repository'
import { translateMain } from '../i18n/main-translate'
import { randomUUID } from 'node:crypto'
import { readdir } from 'node:fs/promises'
import { runProcess } from '@roan/process-host'
import type { RoanFetchResult, RoanMergeResult, RoanMergeInput } from '../../shared/roan/types'

const GIT_TIMEOUT_MS = 60_000
const SHA = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i
const REMOTE = /^[a-z0-9][a-z0-9._-]*$/i

export type GitRunResult = {
  ok: boolean
  code: number
  stdout: string
  stderr: string
}

export async function runGit(
  cwd: string,
  args: string[],
  timeoutMs = GIT_TIMEOUT_MS
): Promise<GitRunResult> {
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    GIT_TERMINAL_PROMPT: '0',
    GCM_INTERACTIVE: 'never',
    LC_ALL: 'C'
  }
  for (const variable of [
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_COMMON_DIR',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES'
  ]) {
    delete env[variable]
  }
  try {
    const { code, timedOut, outputTruncated, stdout, stderr } = await runProcess({
      program: 'git',
      args: ['-C', cwd, ...args],
      timeoutMs,
      maxOutputBytes: 32 * 1024 * 1024,
      killOnOutputLimit: true,
      env
    })
    const ok = code === 0 && !timedOut && !outputTruncated
    return { ok, code: ok ? 0 : code || 1, stdout, stderr }
  } catch {
    return { ok: false, code: 1, stdout: '', stderr: 'git failed' }
  }
}

export function sanitizeRemote(raw: string): string {
  if (!raw.includes('://')) {
    if (raw.includes('@') && !raw.startsWith('git@')) {
      return ''
    }
    return raw.replace(/[?#].*$/, '')
  }
  try {
    const url = new URL(raw)
    url.username = ''
    url.password = ''
    url.search = ''
    url.hash = ''
    return url.href
  } catch {
    return ''
  }
}

/** 从 remote URL 解析 owner/name；非标准地址时原样返回（example-change 也接受 clone URL）。 */
export function parseRepoFromRemote(remoteUrl: string | undefined | null): string | undefined {
  const raw = sanitizeRemote((remoteUrl ?? '').trim())
  if (!raw) {
    return undefined
  }
  // git@host:owner/name.git  |  ssh://git@host/owner/name.git  |  https://host/owner/name.git
  const cleaned = raw.replace(/\.git$/i, '').replace(/\/+$/, '')
  const patterns = [/^[a-zA-Z0-9._-]+@[^:]+:(.+)$/, /^[a-z][a-z0-9+.-]*:\/\/[^/]+\/(.+)$/]
  for (const re of patterns) {
    const m = cleaned.match(re)
    if (m?.[1]) {
      const parts = m[1].split('/').filter(Boolean)
      if (parts.length >= 2) {
        return parts.slice(-2).join('/')
      }
      return m[1]
    }
  }
  // 本地路径 / 未知格式：作为 clone URL 传给服务端匹配
  return raw
}

async function resolveCommit(cwd: string, name: string): Promise<string | null> {
  const res = await runGit(cwd, [
    'rev-parse',
    '--verify',
    '--quiet',
    '--end-of-options',
    `${name}^{commit}`
  ])
  return res.ok && SHA.test(res.stdout.trim()) ? res.stdout.trim() : null
}

async function branchName(cwd: string, ref: string): Promise<string | null> {
  if (!cwd || typeof ref !== 'string') {
    return null
  }
  const name = ref.replace(/^refs\/heads\//, '')
  if (!name || name.startsWith('-') || name.startsWith('refs/')) {
    return null
  }
  return (await runGit(cwd, ['check-ref-format', `refs/heads/${name}`])).ok ? name : null
}

export async function resolveLocalRef(
  cwd: string,
  ref: string,
  remote: string
): Promise<string | null> {
  if (SHA.test(ref) || ref === 'HEAD') {
    return resolveCommit(cwd, ref)
  }
  const name = await branchName(cwd, ref)
  if (!name || !REMOTE.test(remote)) {
    return null
  }
  return (
    (await resolveCommit(cwd, `refs/heads/${name}`)) ??
    resolveCommit(cwd, `refs/remotes/${remote}/${name}`)
  )
}

export async function fetchRef(input: {
  cwd: string
  ref: string
  remote?: string
  repo?: string
}): Promise<RoanFetchResult> {
  const { cwd, ref } = input
  const remote = input.remote?.trim() || 'origin'
  const name = await branchName(cwd, ref)
  if (!cwd || !name || !REMOTE.test(remote) || remote.includes('..')) {
    return {
      ok: false,
      error: translateMain(
        'roan.invalidRepositoryPathRemoteNameOrBranch',
        'Invalid repository path, remote name or branch'
      )
    }
  }
  const source = SHA.test(ref) ? ref : `refs/heads/${name}`
  if (!(await runGit(cwd, ['remote', 'get-url', '--', remote])).ok) {
    return {
      ok: false,
      error: translateMain(
        'roan.remoteNotFoundInThisRepositoryCheckYour',
        'Remote not found in this repository. Check your workspace.'
      )
    }
  }
  if (input.repo) {
    const configured = await runGit(cwd, ['config', '--get', `remote.${remote}.url`])
    const expected = repositoryId(input.repo)
    if (!expected || !configured.ok || expected !== repositoryId(configured.stdout)) {
      return {
        ok: false,
        error: translateMain(
          'roan.repositoryDoesntMatchTheTaskSwitchWorkspaces',
          'Repository doesn’t match the task. Switch workspaces.'
        )
      }
    }
  }
  // 每次拉取使用独立引用，避免并发拉取或同名本地分支改变本次审查的目标。
  const dest = `refs/roan/reviews/${randomUUID()}`
  try {
    const result = await runGit(cwd, [
      'fetch',
      '--no-tags',
      '--no-write-fetch-head',
      '--no-recurse-submodules',
      '--refmap=',
      '--',
      remote,
      `${source}:${dest}`
    ])
    if (!result.ok) {
      return {
        ok: false,
        error: translateMain(
          'roan.fetchFailedCheckTheRepositoryRemoteBranchAnd',
          'Fetch failed. Check the repository, remote branch and read access.'
        )
      }
    }
    const sha = await resolveCommit(cwd, dest)
    if (!sha || (SHA.test(ref) && sha !== ref.toLowerCase())) {
      return {
        ok: false,
        error: translateMain('roan.cantVerifyTheFetchedCommit', 'Can’t verify the fetched commit')
      }
    }
    return { ok: true, remote, ref: sha }
  } finally {
    await runGit(cwd, ['update-ref', '-d', dest])
  }
}

export async function currentHead(
  cwd: string
): Promise<{ branch: string; headSha: string } | null> {
  const [branch, headSha] = await Promise.all([
    runGit(cwd, ['symbolic-ref', '--quiet', '--short', 'HEAD']),
    resolveCommit(cwd, 'HEAD')
  ])
  return headSha ? { headSha, branch: branch.ok ? branch.stdout.trim() : '' } : null
}

const GIT_OPERATIONS = new Set([
  'MERGE_HEAD',
  'CHERRY_PICK_HEAD',
  'REVERT_HEAD',
  'REBASE_HEAD',
  'BISECT_START',
  'rebase-apply',
  'rebase-merge',
  'sequencer'
])

async function operationInProgress(cwd: string): Promise<boolean> {
  // 关联工作树有独立 gitdir，不能假设 cwd/.git 是目录。
  const dir = await runGit(cwd, ['rev-parse', '--absolute-git-dir'])
  if (!dir.ok) {
    return true
  }
  try {
    const entries = await readdir(dir.stdout.trim())
    return entries.some((entry) => GIT_OPERATIONS.has(entry))
  } catch {
    return true
  }
}

type MergeInput = Pick<RoanMergeInput, 'cwd' | 'ref'> & Partial<RoanMergeInput>

export async function mergeRef({
  cwd,
  ref,
  repo,
  targetSha,
  headSha,
  currentBranch
}: MergeInput): Promise<RoanMergeResult> {
  if (
    !cwd ||
    !ref ||
    !currentBranch ||
    !headSha ||
    !targetSha ||
    !SHA.test(targetSha) ||
    !SHA.test(headSha)
  ) {
    return {
      ok: false,
      error: translateMain(
        'roan.reviewTheDiffAgainOnTheTargetBranch',
        'Review the diff again on the target branch first'
      )
    }
  }
  const fetched = await fetchRef({ cwd, ref, repo })
  if (!fetched.ok || !fetched.ref) {
    return { ok: false, error: fetched.error }
  }
  if (fetched.ref !== targetSha) {
    return {
      ok: false,
      error: translateMain(
        'roan.remoteResultChangedReviewTheDiffAgain',
        'Remote result changed. Review the diff again.'
      )
    }
  }
  const status = await runGit(cwd, [
    'status',
    '--porcelain=v1',
    '--untracked-files=normal',
    '--ignore-submodules=none'
  ])
  if (!status.ok || status.stdout || (await operationInProgress(cwd))) {
    return {
      ok: false,
      error: translateMain(
        'roan.finishPendingGitOperationsAndResolveLocalChanges',
        'Finish pending Git operations and resolve local changes before retrying'
      )
    }
  }
  const current = await currentHead(cwd)
  if (!current?.branch || current.branch !== currentBranch || current.headSha !== headSha) {
    return {
      ok: false,
      error: translateMain(
        'roan.branchOrCommitChangedReviewTheDiffAgain',
        'Branch or commit changed. Review the diff again.'
      )
    }
  }
  const branch = current.branch
  const result = await runGit(cwd, ['merge', '--no-edit', '--no-ff', '--', fetched.ref])
  if (result.ok) {
    return { ok: true, merged: true, branch }
  }
  const unmerged = await runGit(cwd, ['diff', '--name-only', '--diff-filter=U'])
  const conflicted = unmerged.ok && !!unmerged.stdout.trim()
  if (conflicted && (await resolveCommit(cwd, 'MERGE_HEAD')) === fetched.ref) {
    const abort = await runGit(cwd, ['merge', '--abort'])
    return {
      ok: false,
      merged: false,
      branch,
      conflict: true,
      error: abort.ok
        ? translateMain('roan.mergeAbortedDueToConflicts', 'Merge aborted due to conflicts')
        : translateMain(
            'roan.cantAbortMergeAutomaticallyCheckYourWorkspace',
            'Can’t abort merge automatically. Check your workspace.'
          )
    }
  }
  return {
    ok: false,
    merged: false,
    branch,
    conflict: conflicted,
    error: translateMain(
      'roan.mergeFailedCheckLocalGitStatus',
      'Merge failed. Check local Git status.'
    )
  }
}
