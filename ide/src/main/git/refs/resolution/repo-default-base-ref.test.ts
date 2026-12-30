import { mkdtemp, realpath, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { gitExecFileAsync } from '../../command-runner/git-exec-file'
import { resolveDefaultBaseRefViaExec } from '../../../../shared/git/refs/git-default-base-ref'
import { readDefaultBaseRefWithLocalGit } from './repo-default-base-ref'
import { withNoCommitsReason } from './repo-has-no-commits'
import { REPO_HAS_NO_COMMITS_TEXT } from '../../../../shared/git/refs/base-ref-failure-message'

let repo: string

async function git(...args: string[]): Promise<void> {
  await gitExecFileAsync(args, { cwd: repo })
}

beforeEach(async () => {
  repo = await realpath(await mkdtemp(join(tmpdir(), 'roan-default-base-ref-')))
  // A developer's global init.defaultBranch would otherwise change the expected default.
  vi.stubEnv('GIT_CONFIG_GLOBAL', join(repo, 'no-global-gitconfig'))
  vi.stubEnv('GIT_CONFIG_NOSYSTEM', '1')
  await git('init', '--initial-branch=trunk')
  const identity = ['-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false']
  await git(...identity, 'commit', '--allow-empty', '-m', 'init')
})

afterEach(async () => {
  vi.unstubAllEnvs()
  await rm(repo, { recursive: true, force: true, maxRetries: 3 })
})

it('falls back to the checked-out branch in a repo with no remote', async () => {
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/trunk')
  await git('checkout', '--detach')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBeNull()
  await git('checkout', '--orphan', 'unborn')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBeNull()
})

it('matches nested branch names exactly and ignores tags and descendants', async () => {
  await git('checkout', '-b', 'team/trunk')
  await git('config', 'init.defaultBranch', 'missing')
  await git('branch', 'missing/child')
  await git('tag', 'missing')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/team/trunk')
})

it('prefers an existing init.defaultBranch over the checked-out branch', async () => {
  await git('checkout', '-b', 'feature')
  await git('config', 'init.defaultBranch', 'mainline')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/feature')
  await git('branch', 'mainline')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/mainline')
})

// Was "a repo with a remote never guesses": that left single-branch clones with no way to start a task.
// A repo that names no default now falls back to branches it really has, and only then to none.
it('uses the current branch when a repo has a remote but nothing fetched from it', async () => {
  await git('remote', 'add', 'upstream', 'https://example.invalid/repo.git')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/trunk')
  await git('checkout', '--detach')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBeNull()
})

it('starts from the only branch of a single-branch shallow clone', async () => {
  await git('checkout', '-b', 'team/work')
  const clone = join(repo, 'clone')
  await git('clone', '--depth=1', '--single-branch', '--branch=team/work', `file://${repo}`, clone)
  // Older servers and `git fetch`-built checkouts record no origin/HEAD.
  await git('-C', clone, 'update-ref', '--no-deref', '-d', 'refs/remotes/origin/HEAD')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: clone })).resolves.toBe('origin/team/work')
  // Guesses stay out of merge and cleanup checks: the guessed base can be the work branch itself.
  await expect(
    resolveDefaultBaseRefViaExec((argv) => gitExecFileAsync(argv, { cwd: clone }))
  ).resolves.toBeNull()

  await git('-C', clone, 'checkout', '--detach')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: clone })).resolves.toBe('origin/team/work')
  await git('-C', clone, 'update-ref', 'refs/remotes/origin/other', 'HEAD')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: clone })).resolves.toBeNull()
})

it('prefers the upstream of the current branch, unless that ref is gone', async () => {
  await git('remote', 'add', 'fork', 'https://example.invalid/repo.git')
  await git('update-ref', 'refs/remotes/fork/dev', 'HEAD')
  await git('config', 'branch.trunk.remote', 'fork')
  await git('config', 'branch.trunk.merge', 'refs/heads/dev')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('fork/dev')
  await git('update-ref', '-d', 'refs/remotes/fork/dev')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('refs/heads/trunk')
})

it('keeps main ahead of the current branch in an ordinary repo with a remote', async () => {
  await git('remote', 'add', 'origin', 'https://example.invalid/repo.git')
  await git('update-ref', 'refs/remotes/origin/trunk', 'HEAD')
  await git('branch', 'main')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('main')
  await git('update-ref', 'refs/remotes/origin/main', 'HEAD')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: repo })).resolves.toBe('origin/main')
})

it('has no base in an empty repo, with or without a remote', async () => {
  const empty = join(repo, 'empty')
  await git('init', '--initial-branch=main', empty)
  await expect(readDefaultBaseRefWithLocalGit({ cwd: empty })).resolves.toBeNull()
  await git('-C', empty, 'remote', 'add', 'origin', 'https://example.invalid/repo.git')
  await expect(readDefaultBaseRefWithLocalGit({ cwd: empty })).resolves.toBeNull()
})

it('blames missing commits only when the repo really has none', async () => {
  await expect(withNoCommitsReason('No base.', repo)).resolves.toBe('No base.')
  await git('init', '--initial-branch=main', 'empty')
  await expect(withNoCommitsReason('No base.', join(repo, 'empty'))).resolves.toBe(
    `No base. ${REPO_HAS_NO_COMMITS_TEXT}`
  )
})
