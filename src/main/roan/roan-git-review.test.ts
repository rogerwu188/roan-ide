import { runProcessSync } from '@roan/process-host'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { getDiff, mergeRef, readRepoInfo, parseUnifiedDiff } from './roan-git'

let root: string
let cwd: string
let origin: string
const ref = 'ar/t_demo'
function git(dir: string, ...args: string[]): string {
  const result = runProcessSync({ program: 'git', args: ['-C', dir, ...args] })
  if (result.code !== 0 || result.timedOut) {
    throw new Error(`Fixture git ${args[0]} failed`)
  }
  return result.stdout.trim()
}

beforeEach(() => {
  for (const name of Object.keys(process.env)) {
    if (name.startsWith('GIT_')) {
      vi.stubEnv(name, undefined)
    }
  }
  root = mkdtempSync(join(tmpdir(), 'roan-git-review-'))
  vi.stubEnv('GIT_CONFIG_GLOBAL', join(root, 'empty-config'))
  vi.stubEnv('GIT_CONFIG_NOSYSTEM', '1')
  vi.stubEnv('GIT_ALLOW_PROTOCOL', 'file')
  vi.stubEnv('GIT_AUTHOR_NAME', 'Tester')
  vi.stubEnv('GIT_AUTHOR_EMAIL', 'test@example.invalid')
  vi.stubEnv('GIT_COMMITTER_NAME', 'Tester')
  vi.stubEnv('GIT_COMMITTER_EMAIL', 'test@example.invalid')
  origin = join(root, 'upstream')
  cwd = join(root, 'work')
  git(root, 'init', '-b', 'main', origin)
  git(origin, 'commit', '--allow-empty', '-m', 'base')
  git(root, 'clone', origin, cwd)
  git(origin, 'switch', '-c', ref)
  writeFileSync(join(origin, 'result.txt'), 'done\n')
  git(origin, 'add', 'result.txt')
  git(origin, 'commit', '-m', 'remote result')
})
afterEach(() => {
  vi.unstubAllEnvs()
  rmSync(root, { recursive: true, force: true })
})

it('cannot use an unrelated FETCH_HEAD for preview or merge', async () => {
  git(cwd, 'fetch', 'origin', ref)
  const before = git(cwd, 'rev-parse', 'HEAD')
  const input = {
    cwd,
    ref: 'ar/t_missing',
    fetch: false,
    headSha: before,
    targetSha: git(cwd, 'rev-parse', 'FETCH_HEAD'),
    currentBranch: 'main'
  }
  expect.soft((await getDiff(input)).ok).toBe(false)
  expect.soft((await mergeRef(input)).ok).toBe(false)
  expect(git(cwd, 'rev-parse', 'HEAD')).toBe(before)
})

it('rejects deleted remote branches even with a stale tracking ref', async () => {
  git(cwd, 'fetch', 'origin', ref)
  git(origin, 'switch', 'main')
  git(origin, 'branch', '-D', ref)
  expect((await getDiff({ cwd, ref })).ok).toBe(false)
})

it('reviews and merges the remote commit even when a local branch has the same name', async () => {
  git(cwd, 'branch', ref)
  const result = await getDiff({ cwd, ref })
  expect(result.files?.map((file) => file.path)).toEqual(['result.txt'])
  expect(result.targetSha).toBe(git(origin, 'rev-parse', 'HEAD'))
  const merged = await mergeRef({
    cwd,
    ref,
    headSha: result.headSha,
    targetSha: result.targetSha,
    currentBranch: result.currentBranch
  })
  expect(merged.ok).toBe(true)
  expect(git(cwd, 'rev-parse', 'HEAD^2')).toBe(git(origin, 'rev-parse', 'HEAD'))
})

it('rejects a changed branch, dirty worktree or updated remote after review', async () => {
  const { currentBranch, headSha, targetSha } = await getDiff({ cwd, ref })
  expect(headSha).toBeDefined()
  const input = { cwd, ref, currentBranch, headSha, targetSha }
  git(cwd, 'switch', '-c', 'other')
  expect((await mergeRef(input)).ok).toBe(false)
  git(cwd, 'switch', 'main')
  writeFileSync(join(cwd, 'untracked'), 'user data')
  expect((await mergeRef(input)).ok).toBe(false)
  rmSync(join(cwd, 'untracked'))
  git(origin, 'commit', '--allow-empty', '-m', 'updated')
  expect((await mergeRef(input)).ok).toBe(false)
  expect(git(cwd, 'rev-parse', 'HEAD')).toBe(headSha)
})

it('does not offer merge when HEAD is detached, the input is untrusted or the repository differs', async () => {
  for (const invalid of [
    '-u',
    'ar/t_demo:refs/heads/main',
    'ar/*',
    'ar/t_demo@{0}',
    'refs/tags/demo'
  ]) {
    expect((await getDiff({ cwd, ref: invalid })).ok).toBe(false)
  }
  expect((await getDiff({ cwd, ref, repo: 'other/project' })).ok).toBe(false)
  const targetSha = git(origin, 'rev-parse', 'HEAD')
  const review = await getDiff({ cwd, ref: targetSha })
  expect(review.targetSha).toBe(targetSha)
  expect(git(cwd, 'for-each-ref', 'refs/roan/reviews/')).toBe('')
  git(cwd, 'switch', '--detach')
  const detached = await getDiff({ cwd, ref })
  expect(detached.ok).toBe(true)
  expect(detached.currentBranch).toBeUndefined()
  expect(
    (
      await mergeRef({
        cwd,
        ref,
        headSha: review.headSha,
        targetSha,
        currentBranch: review.currentBranch
      })
    ).ok
  ).toBe(false)
})

it('refuses when HEAD changes on the same branch and safely aborts a fresh conflicting merge', async () => {
  const old = await getDiff({ cwd, ref })
  writeFileSync(join(cwd, 'result.txt'), 'local\n')
  git(cwd, 'add', 'result.txt')
  git(cwd, 'commit', '-m', 'local result')
  const before = git(cwd, 'rev-parse', 'HEAD')
  expect(
    (
      await mergeRef({
        cwd,
        ref,
        headSha: old.headSha,
        currentBranch: old.currentBranch,
        targetSha: old.targetSha
      })
    ).ok
  ).toBe(false)
  const { currentBranch, headSha, targetSha } = await getDiff({ cwd, ref })
  const input = { cwd, ref, currentBranch, headSha, targetSha }
  const result = await mergeRef(input)
  expect(result.conflict).toBe(true)
  expect(git(cwd, 'status', '--porcelain')).toBe('')
  expect(git(cwd, 'rev-parse', 'HEAD')).toBe(before)
  expect(() => git(cwd, 'merge', '--no-edit', targetSha!)).toThrow()
  const conflicts = git(cwd, 'status', '--porcelain')
  expect((await mergeRef(input)).ok).toBe(false)
  expect(git(cwd, 'status', '--porcelain')).toBe(conflicts)
  expect(git(cwd, 'rev-parse', 'MERGE_HEAD')).toBe(targetSha)
})

it('strips userinfo, query and fragment before returning repository info', async () => {
  git(
    cwd,
    'remote',
    'set-url',
    'origin',
    'https://user@example.invalid/owner/repo.git?view=raw#top'
  )
  const info = await readRepoInfo(cwd)
  expect(info.remoteUrl).toBe('https://example.invalid/owner/repo.git')
  expect(info.repo).toBe('owner/repo')
})

it('checks the host and complete project path before fetching GitHub and nested GitLab repos', async () => {
  const github = 'git@github.com:team/Repo.git'
  const gitlab = 'https://gitlab.example/group/team/repo.git'
  const local = `url.${origin.replaceAll('\\', '/')}.insteadOf`
  git(cwd, 'config', '--add', local, github)
  git(cwd, 'config', '--add', local, gitlab)
  git(cwd, 'remote', 'set-url', 'origin', github)
  const review = await getDiff({ cwd, ref, repo: 'team/repo' })
  expect(review.ok).toBe(true)
  git(cwd, 'remote', 'set-url', 'origin', gitlab)
  const { targetSha, headSha, currentBranch } = review
  expect(
    (await mergeRef({ cwd, ref, repo: 'team/repo', targetSha, headSha, currentBranch })).ok
  ).toBe(false)
  expect(git(cwd, 'rev-parse', 'HEAD')).toBe(headSha)
  for (const repo of [
    'team/repo',
    'https://github.com/team/repo',
    'https://gitlab.example/other/team/repo',
    'https://gitlab.other/group/team/repo'
  ]) {
    expect((await getDiff({ cwd, ref, repo })).ok).toBe(false)
  }
  expect((await getDiff({ cwd, ref, repo: 'git@gitlab.example:group/team/repo.git' })).ok).toBe(
    true
  )
})

it('preserves an interrupted cherry-pick even when the index is clean', async () => {
  const { targetSha, headSha, currentBranch } = await getDiff({ cwd, ref })
  expect(() => git(cwd, 'cherry-pick', 'HEAD')).toThrow()
  expect(git(cwd, 'status', '--porcelain')).toBe('')
  expect(git(cwd, 'rev-parse', 'CHERRY_PICK_HEAD')).toBe(headSha)
  expect((await mergeRef({ cwd, ref, targetSha, headSha, currentBranch })).ok).toBe(false)
  expect(git(cwd, 'rev-parse', 'CHERRY_PICK_HEAD')).toBe(headSha)
  expect(git(cwd, 'rev-parse', 'HEAD')).toBe(headSha)
})

it('keeps additions and deletions which look like file headers inside a hunk', () => {
  const [file] = parseUnifiedDiff(
    ['diff --git a/a b/a', '--- a/a', '+++ b/a', '@@ -1 +1 @@', '--- before', '+++ after'].join(
      '\n'
    )
  )
  expect(file?.hunks[0]?.lines.map((line) => line.text)).toEqual(['-- before', '++ after'])
})
