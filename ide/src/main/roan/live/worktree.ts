import { constants } from 'node:fs'
import { lstat, mkdir, open, readdir, realpath, rename, unlink } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { record } from './live-protocol'
import { publishLiveFileWrite } from './live-file-writes'

export type Arguments = Record<string, unknown>

export function text(args: Arguments, key: string): string {
  const value = args[key]
  if (typeof value !== 'string') {
    throw new Error(`Missing or invalid ${key}`)
  }
  return value
}

export function integer(value: unknown, fallback: number, max = 10000): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
    ? Math.min(value, max)
    : fallback
}

async function info(path: string) {
  try {
    return await lstat(path)
  } catch (error) {
    if (record(error) && error.code === 'ENOENT') {
      return undefined
    }
    throw error
  }
}

function replace(content: string, edit: Arguments): string {
  const before = text(edit, 'old_string')
  const after = text(edit, 'new_string')
  const index = content.indexOf(before)
  if (!before || index === -1 || before === after) {
    throw new Error('The old text must match and the new text must be different.')
  }
  if (edit.replace_all === true) {
    return content.split(before).join(after)
  }
  if (content.includes(before, index + before.length)) {
    throw new Error('The old text matches more than once. Include more surrounding text.')
  }
  return content.slice(0, index) + after + content.slice(index + before.length)
}

function notebook(content: string, args: Arguments): string {
  const data: unknown = JSON.parse(content)
  if (!record(data) || !Array.isArray(data.cells) || !data.cells.every(record)) {
    throw new Error('Invalid notebook')
  }
  const { cells } = data
  const index =
    args.cell_id === undefined ? -1 : cells.findIndex((cell) => cell.id === args.cell_id)
  if (index < 0 && (args.cell_id !== undefined || args.edit_mode !== 'insert')) {
    throw new Error('Cell not found')
  }
  if (args.edit_mode === 'delete') {
    cells.splice(index, 1)
  } else {
    const inserting = args.edit_mode === 'insert'
    const original: Arguments = inserting ? { id: randomUUID(), metadata: {} } : cells[index]
    const cell: Arguments = {
      ...original,
      cell_type: args.cell_type ?? original.cell_type ?? 'code',
      source: text(args, 'new_source')
    }
    if (cell.cell_type === 'code') {
      cell.execution_count = null
      cell.outputs = []
    } else {
      delete cell.execution_count
      delete cell.outputs
    }
    cells.splice(inserting ? index + 1 : index, inserting ? 0 : 1, cell)
  }
  return `${JSON.stringify(data, null, 1)}\n`
}

export type ChangePreview = { path: string; before: string | null; after: string }

export class LiveWorktree {
  private root: Promise<string>
  private readonly selected: string
  private writes = Promise.resolve()

  constructor(cwd: string) {
    this.selected = resolve(cwd)
    this.root = realpath(cwd)
  }

  async path(
    name: string,
    create: boolean | 'preview' = false,
    directories?: string[]
  ): Promise<string> {
    const root = await this.root
    // macOS often exposes an absolute folder through an alias such as /var -> /private/var.
    // Resolve the selected root only. Every descendant still passes the no-symlink checks.
    const local = relative(this.selected, resolve(this.selected, name))
    const path =
      isAbsolute(local) || local === '..' || local.startsWith(`..${sep}`)
        ? resolve(root, name)
        : resolve(root, local)
    const rel = relative(root, path)
    const parts = rel.split(sep)
    if (isAbsolute(rel) || parts.some((part) => part === '..' || /^\.git$/i.test(part))) {
      throw new Error('Path outside the working tree')
    }
    let current = root
    for (const part of parts) {
      current = join(current, part)
      let stat = await info(current)
      if (!stat && create === 'preview') {
        break
      }
      if (!stat && create && current !== path) {
        await mkdir(current)
        directories?.push(current)
        stat = await lstat(current)
      }
      if (!stat && create && current === path) {
        break
      }
      if (!stat || stat.isSymbolicLink() || (!stat.isDirectory() && !stat.isFile())) {
        throw new Error(`Missing or unsafe path: ${name}`)
      }
      if (stat.isFile() && stat.nlink > 1) {
        throw new Error('Cannot follow hard links')
      }
      if (relative(current, await realpath(current)) !== '') {
        throw new Error('Path changed during resolution')
      }
    }
    return path
  }

  private async bytes(name: string): Promise<Buffer> {
    const path = await this.path(name)
    const file = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0))
    try {
      const stat = await file.stat()
      if (!stat.isFile() || stat.nlink !== 1 || stat.size > 4 * 1024 * 1024) {
        throw new Error('Expected a single file up to 4 MiB')
      }
      return await file.readFile()
    } finally {
      await file.close()
    }
  }

  async read(name: string): Promise<string> {
    const data = await this.bytes(name)
    if (data.includes(0)) {
      throw new Error('Binary file')
    }
    return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(data)
  }

  async imageUrl(name: string): Promise<string> {
    const data = await this.bytes(name)
    const header = data.subarray(0, 12).toString('hex')
    const kind = header.startsWith('89504e470d0a1a0a')
      ? 'png'
      : header.startsWith('ffd8ff')
        ? 'jpeg'
        : /^47494638(37|39)61/.test(header)
          ? 'gif'
          : /^52494646.{8}57454250/.test(header)
            ? 'webp'
            : null
    if (!kind || data.length > 3_000_000) {
      throw new Error('Unsupported inline image')
    }
    return `data:image/${kind};base64,${data.toString('base64')}`
  }

  async list(args: Arguments): Promise<string> {
    const names = await readdir(
      await this.path(args.path === undefined ? '.' : text(args, 'path')),
      {
        withFileTypes: true
      }
    )
    return names
      .filter((entry) => entry.name !== '.git' && !entry.isSymbolicLink())
      .slice(0, 2000)
      .map((entry) => entry.name + (entry.isDirectory() ? '/' : ''))
      .join('\n')
  }

  async lines(args: Arguments): Promise<string> {
    const content = await this.read(text(args, 'file_path'))
    const start = Math.max(0, integer(args.offset, 1, Number.MAX_SAFE_INTEGER) - 1)
    return content
      .split(/\r?\n/)
      .slice(start, start + integer(args.limit, 2000))
      .map((line, i) => `${String(start + i + 1)}\t${line.slice(0, 2000)}`)
      .join('\n')
      .slice(0, 256000)
  }

  async preview(tool: string, args: Arguments): Promise<ChangePreview> {
    const name = text(args, tool === 'NotebookEdit' ? 'notebook_path' : 'file_path')
    const path = await this.path(name, tool === 'Write' ? 'preview' : false)
    const before = (await info(path)) ? await this.read(name) : null
    if (tool === 'Write') {
      return { path, before, after: text(args, 'content') }
    }
    if (before === null) {
      throw new Error('File not found')
    }
    if (tool === 'NotebookEdit') {
      return { path, before, after: notebook(before, args) }
    }
    const edits = tool === 'MultiEdit' ? args.edits : [args]
    if (!Array.isArray(edits) || !edits.length || !edits.every(record)) {
      throw new Error('Invalid edits')
    }
    let after = before
    for (const edit of edits) {
      after = replace(after, edit)
    }
    return { path, before, after }
  }

  write(
    tool: string,
    args: Arguments,
    signal: AbortSignal,
    preview?: ChangePreview
  ): Promise<string> {
    const next = this.writes.then(() => this.apply(tool, args, signal, preview))
    this.writes = next.then(
      () => {},
      () => {}
    )
    return next
  }

  private async apply(
    tool: string,
    args: Arguments,
    signal: AbortSignal,
    preview?: ChangePreview
  ): Promise<string> {
    signal.throwIfAborted()
    const change = preview ?? (await this.preview(tool, args))
    signal.throwIfAborted()
    const name = text(args, tool === 'NotebookEdit' ? 'notebook_path' : 'file_path')
    const directories: string[] = []
    const path = await this.path(name, tool === 'Write', directories)
    const original = await info(path)
    if (path !== change.path || (original ? await this.read(name) : null) !== change.before) {
      throw new Error('File changed. Read it again before editing.')
    }
    const content = change.after
    // Publish only after every edit matched and the old file is still the one we read.
    const stage = join(dirname(path), `.roan-${randomUUID()}`)
    const file = await open(stage, 'wx', original?.mode ?? 0o666)
    try {
      await file.writeFile(content, { signal })
      await file.close()
      const latest = await info(await this.path(name, tool === 'Write'))
      if (latest?.ino !== original?.ino || latest?.ctimeMs !== original?.ctimeMs) {
        throw new Error('File changed. Read it again before editing.')
      }
      signal.throwIfAborted()
      await rename(stage, path)
      publishLiveFileWrite({
        selected: this.selected,
        root: await this.root,
        path,
        created: !original,
        directories
      })
    } finally {
      await file.close()
      await unlink(stage).catch(() => {})
    }
    return original ? `Updated ${path}` : `File created successfully at: ${path}`
  }
}
