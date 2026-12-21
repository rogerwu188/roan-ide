import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it } from 'vitest'
import type { RoanLineComment } from '../../shared/roan/types'
import { readReviewComments, reviewOwner, writeReviewComments } from './roan-review-comments'

const server = 'https://one.example.invalid'
const owner = reviewOwner(server, 'first@example.invalid')!
const scope = { owner, taskId: 'a', project: 'site', ref: 'ar/a', repo: 'team/site' }
const comment: RoanLineComment = {
  id: '1',
  line: 17,
  file: 'shared.ts',
  side: 'new',
  text: '仅任务 A',
  createdAt: '2026-12-18T00:00:00Z'
}

let root: string
beforeEach(async () => {
  const cache = join(process.cwd(), 'node_modules', '.cache')
  await mkdir(cache, { recursive: true })
  root = await mkdtemp(join(cache, 'roan-review-'))
})
afterEach(async () => {
  if (root) {
    await rm(root, { recursive: true, force: true })
  }
})

it('keeps unowned legacy data out of every review and isolates each part of the task identity', async () => {
  const legacy = join(root, 'roan-line-comments.json')
  const original = JSON.stringify([comment])
  await writeFile(legacy, original)
  expect(await readReviewComments(root, scope, owner)).toEqual([])
  await writeReviewComments(root, scope, owner, [comment])
  const variants = [
    { taskId: 'b' },
    { project: 'admin' },
    { ref: 'ar/b' },
    { repo: 'team/web' },
    { owner: reviewOwner(server, 'other@example.invalid')! },
    { owner: reviewOwner('https://two.example.invalid', 'first@example.invalid')! }
  ]
  for (const change of variants) {
    const other = { ...scope, ...change }
    expect(await readReviewComments(root, other, other.owner)).toEqual([])
  }
  const b = { ...scope, taskId: 'b' }
  await Promise.all([
    writeReviewComments(root, b, owner, [{ ...comment, text: '仅任务 B' }]),
    writeReviewComments(root, scope, owner, [])
  ])
  expect(await readReviewComments(root, scope, owner)).toEqual([])
  expect(await readReviewComments(root, b, owner)).toEqual([{ ...comment, text: '仅任务 B' }])
  expect(await readFile(legacy, 'utf8')).toBe(original)
})

it('rejects stale and anonymous account access and invalid writes without losing comments', async () => {
  await writeReviewComments(root, scope, owner, [comment])
  for (const stale of [reviewOwner(server, 'other@example.invalid'), reviewOwner(server, '')]) {
    await expect(readReviewComments(root, scope, stale)).rejects.toThrow()
    await expect(writeReviewComments(root, scope, stale, [])).rejects.toThrow()
  }
  await expect(writeReviewComments(root, { ...scope, taskId: ' ' }, owner, [])).rejects.toThrow()
  await expect(
    writeReviewComments(root, scope, owner, [{ ...comment, line: -1 }])
  ).rejects.toThrow()
  expect(await readReviewComments(root, scope, owner)).toEqual([comment])
})

it('contains path-like identifiers and signals damaged data instead of replacing it with an empty review', async () => {
  const suspicious = { ...scope, taskId: '../../other', ref: '../ref' }
  await writeReviewComments(root, suspicious, owner, [comment])
  const directory = join(root, 'roan-reviews')
  const files = await readdir(directory)
  expect(files).toHaveLength(1)
  expect(files[0]).toMatch(/^[0-9a-f]{64}\.json$/)
  const file = join(directory, files[0])
  await writeFile(file, '[{')
  await expect(readReviewComments(root, suspicious, owner)).rejects.toThrow()
  expect(await readFile(file, 'utf8')).toBe('[{')
})
