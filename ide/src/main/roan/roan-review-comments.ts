import { translateMain } from '../i18n/main-translate'
import { createHash, randomUUID } from 'node:crypto'
import { mkdir, readFile, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { RoanLineComment, RoanReviewScope } from '../../shared/roan/types'
import { renameWithWindowsRetry } from '../filesystem/windows-rename-retry'

function digest(fields: (string | undefined)[]): string {
  return createHash('sha256').update(JSON.stringify(fields)).digest('hex')
}

// Do not use a display name or any credential material as a persistent account identifier.
export function reviewOwner(baseUrl: string, email?: string): string | undefined {
  if (typeof email !== 'string' || !email.trim() || !baseUrl) {
    return undefined
  }
  return digest([baseUrl.replace(/\/+$/, ''), email.trim().toLowerCase()])
}

function reviewFile(directory: string, scope: RoanReviewScope, owner: string | undefined): string {
  if (!owner || owner !== scope?.owner) {
    throw new Error(
      translateMain(
        'roan.reviewAccountChangedReopenTheTask',
        'Review account changed. Reopen the task.'
      )
    )
  }
  const { taskId, ref, project, repo } = scope
  const required = [taskId, ref]
  const fields = [...required, ...[project, repo].filter((field) => field !== undefined)]
  if (fields.some((field) => typeof field !== 'string' || !field.trim() || field.length > 4096)) {
    throw new Error(translateMain('roan.invalidReviewTask', 'Invalid review task'))
  }
  return join(directory, `${digest([owner, taskId, ref, project, repo])}.json`)
}

function checkedComments(value: unknown): RoanLineComment[] {
  if (!Array.isArray(value)) {
    throw new Error(translateMain('roan.invalidCommentFormat', 'Invalid comment format'))
  }
  return value.map((entry: RoanLineComment) => {
    if (
      !entry ||
      ![entry.id, entry.file, entry.text, entry.createdAt].every(
        (field) => typeof field === 'string' && field.trim()
      ) ||
      (entry.side !== 'old' && entry.side !== 'new') ||
      !Number.isSafeInteger(entry.line) ||
      entry.line < 1
    ) {
      throw new Error(translateMain('roan.invalidCommentFormat', 'Invalid comment format'))
    }
    const { id, file, line, side, text, createdAt } = entry
    return { id, file, line, side, text, createdAt }
  })
}

// Legacy roan-line-comments.json has no task or account information. Leave it untouched.
export async function readReviewComments(
  userData: string,
  scope: RoanReviewScope,
  owner: string | undefined
): Promise<RoanLineComment[]> {
  const file = reviewFile(join(userData, 'roan-reviews'), scope, owner)
  try {
    return checkedComments(JSON.parse(await readFile(file, 'utf8')))
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return []
    }
    throw new Error(
      translateMain('roan.couldntLoadReviewComments', 'Couldn’t load review comments')
    )
  }
}

export async function writeReviewComments(
  userData: string,
  scope: RoanReviewScope,
  owner: string | undefined,
  comments: RoanLineComment[]
): Promise<void> {
  const directory = join(userData, 'roan-reviews')
  const file = reviewFile(directory, scope, owner)
  const data = JSON.stringify(checkedComments(comments))
  await mkdir(directory, { recursive: true, mode: 0o700 })
  const temp = `${file}.${randomUUID()}.tmp`
  try {
    await writeFile(temp, data, { flag: 'wx', mode: 0o600 })
    await renameWithWindowsRetry(temp, file)
  } catch {
    await unlink(temp).catch(() => undefined)
    throw new Error(
      translateMain('roan.couldntSaveReviewComments', 'Couldn’t save review comments')
    )
  }
}
