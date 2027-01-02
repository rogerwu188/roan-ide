import { createHash, randomBytes } from 'node:crypto'
import type { BigIntStats } from 'node:fs'
import { lstat, mkdir, readFile, readdir, unlink, writeFile } from 'node:fs/promises'
import { dirname, join, win32, posix } from 'node:path'
import { renameWithWindowsRetry } from '../filesystem/windows-rename-retry'
import type {
  RoanChatOutputSaveInput,
  RoanChatResult,
  RoanPendingDownload
} from '../../shared/roan/types'

type Scope = Omit<RoanChatOutputSaveInput, 'id'>
type Entry = Scope &
  RoanPendingDownload & {
    target: string
    nonce: string
    identity: string
    completed: number[]
  }

const partName = /^\.roan-[a-f0-9]{24}\.part$/
const week = 7 * 24 * 60 * 60 * 1000

// The owner digest already includes the site. Never persist a grant or credentials.
function key({ expectedOwner, project, taskId, id }: RoanChatOutputSaveInput) {
  return createHash('sha256')
    .update(JSON.stringify([expectedOwner, project, taskId, id]))
    .digest('hex')
}

export function partPath(
  target: string,
  nonce: string,
  paths = process.platform === 'win32' ? win32 : posix
) {
  if (
    !paths.isAbsolute(target) ||
    !/^[a-f0-9]{24}$/.test(nonce) ||
    !paths.basename(target) ||
    paths.normalize(target) !== target ||
    (paths === win32 &&
      ((!paths.parse(target).root.includes(':') && !target.startsWith('\\\\')) ||
        /[:<>|"?*]/.test(target.slice(paths.parse(target).root.length))))
  ) {
    throw new Error('Invalid download path')
  }
  return paths.join(paths.dirname(target), `.roan-${nonce}.part`)
}

export function fileIdentity(stat: BigIntStats) {
  return `${stat.dev}:${stat.ino}:${stat.birthtimeNs}`
}

export async function matchesPart(path: string, identity: string, removing = false) {
  const stat = await lstat(path, { bigint: true }).catch((error: NodeJS.ErrnoException) => {
    if (!removing && error.code !== 'ENOENT') {
      throw error
    }
    return undefined
  })
  return (
    !!stat && stat.isFile() && (removing || stat.nlink === 1n) && fileIdentity(stat) === identity
  )
}

export type DownloadJob = {
  previous?: Entry
  signal: AbortSignal
  save: (entry: Omit<Entry, keyof Scope | 'id'>) => Promise<void>
  discard: () => Promise<void>
}

export class DownloadJournal {
  private readonly directory: string
  private readonly records = new Map<string, Entry>()
  private readonly active = new Map<string, AbortController>()
  private readonly ready: Promise<void>

  constructor(userData: string, downloads: string) {
    this.directory = join(userData, 'roan-downloads')
    this.ready = this.load(downloads)
  }

  private async load(downloads: string) {
    const files = await readdir(this.directory).catch((error: NodeJS.ErrnoException) =>
      error.code === 'ENOENT' ? [] : undefined
    )
    if (!files) {
      return
    }
    const protectedParts = new Set<string>()
    let canSweep = true
    for (const file of files) {
      if (!/^[a-f0-9]{64}\.json$/.test(file)) {
        continue
      }
      try {
        const entry: Entry = JSON.parse(await readFile(join(this.directory, file), 'utf8'))
        const temp = partPath(entry.target, entry.nonce)
        if (
          file !== `${key(entry)}.json` ||
          !Number.isSafeInteger(entry.size) ||
          entry.size < 0 ||
          !/^[a-f0-9]{64}$/i.test(entry.sha256) ||
          typeof entry.name !== 'string' ||
          !Array.isArray(entry.completed) ||
          !entry.completed.every(Number.isSafeInteger)
        ) {
          canSweep = false
          continue
        }
        protectedParts.add(temp)
        this.records.set(key(entry), entry)
      } catch {
        canSweep = false
      }
    }
    if (!canSweep) {
      return
    }
    // Legacy downloads used exactly 12 random bytes, a private regular file, and no sidecar.
    for (const file of await readdir(downloads).catch(() => [])) {
      const temp = join(downloads, file)
      if (!partName.test(file) || protectedParts.has(temp)) {
        continue
      }
      const stat = await lstat(temp).catch(() => undefined)
      if (
        stat?.isFile() &&
        stat.nlink === 1 &&
        stat.mtimeMs < Date.now() - week &&
        (!process.getuid || (stat.uid === process.getuid() && (stat.mode & 0o077) === 0))
      ) {
        await unlink(temp).catch(() => undefined)
      }
    }
  }

  async pending(scope: Scope): Promise<RoanPendingDownload[]> {
    await this.ready
    return [...this.records.values()]
      .filter(
        (entry) =>
          entry.expectedOwner === scope.expectedOwner &&
          entry.project === scope.project &&
          entry.taskId === scope.taskId
      )
      .map(({ id, name, size, sha256 }) => ({ id, name, size, sha256 }))
  }

  private async discard(k: string) {
    const entry = this.records.get(k)
    if (!entry) {
      return
    }
    const temp = partPath(entry.target, entry.nonce)
    if (await matchesPart(temp, entry.identity, true)) {
      await unlink(temp)
    }
    await unlink(join(this.directory, `${k}.json`)).catch(() => undefined)
    this.records.delete(k)
  }

  async cancel(input: RoanChatOutputSaveInput) {
    await this.ready
    const k = key(input)
    const active = this.active.get(k)
    if (active) {
      active.abort()
    } else {
      await this.discard(k)
    }
  }

  async run(
    input: RoanChatOutputSaveInput,
    execute: (job: DownloadJob) => Promise<RoanChatResult>
  ): Promise<RoanChatResult> {
    await this.ready
    const k = key(input)
    if (this.active.has(k)) {
      return { ok: false, errorCode: 'DOWNLOAD_BUSY' }
    }
    const controller = new AbortController()
    this.active.set(k, controller)
    const { expectedOwner, project, taskId, id } = input
    const path = join(this.directory, `${k}.json`)
    let pending = Promise.resolve()
    try {
      return await execute({
        previous: this.records.get(k),
        signal: controller.signal,
        discard: () => this.discard(k),
        save: (data) => {
          const entry = { expectedOwner, project, taskId, id, ...data }
          pending = pending.then(async () => {
            await mkdir(dirname(path), { recursive: true, mode: 0o700 })
            const next = `${path}.${randomBytes(8).toString('hex')}`
            try {
              await writeFile(next, JSON.stringify(entry), { flag: 'wx', mode: 0o600 })
              await renameWithWindowsRetry(next, path)
              this.records.set(k, entry)
            } finally {
              await unlink(next).catch(() => undefined)
            }
          })
          return pending
        }
      })
    } finally {
      try {
        if (controller.signal.aborted) {
          await this.discard(k)
        }
      } finally {
        this.active.delete(k)
      }
    }
  }
}
