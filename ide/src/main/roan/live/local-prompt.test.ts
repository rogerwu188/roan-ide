import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it } from 'vitest'
import { codexWire } from './codex-wire'
import { claudeWire } from './claude-wire'
import { localPrompt } from './local-prompt'

let folder: string
let cwd: string
beforeEach(async () => {
  folder = await mkdtemp(join(tmpdir(), 'live-prompt-'))
  cwd = join(folder, 'project')
  await mkdir(cwd)
})
afterEach(async () => {
  await rm(folder, { recursive: true, force: true })
})

it('echoes a confirmed Claude prompt once, without copying the expanded file into history', async () => {
  await writeFile(join(cwd, 'note.txt'), 'attachment contents')
  const echoes: unknown[] = []
  const wire = claudeWire(
    { sessionId: 'test', instructions: '', catalog: { adapter: 'claude_code', models: [] } },
    cwd,
    (message) => echoes.push(message),
    () => {}
  )
  const message = { role: 'user', content: 'Read @note.txt' }
  const input = await wire.input({ type: 'user', uuid: 'first', message })
  expect(JSON.stringify(input)).toContain('attachment contents')
  wire.startTurn?.('first')
  expect(echoes).toEqual([])
  wire.output({ type: 'stream_event' })
  wire.output({ type: 'assistant' })
  expect(echoes).toEqual([
    {
      type: 'user',
      uuid: 'first',
      isReplay: true,
      session_id: 'test',
      parent_tool_use_id: null,
      message
    }
  ])
})

it('preserves ordinary text and never follows references outside the worktree', async () => {
  await writeFile(join(folder, 'private'), 'not for upload')
  const wire = claudeWire(
    { sessionId: 'test', instructions: '', catalog: { adapter: 'claude_code', models: [] } },
    cwd,
    () => {},
    () => {}
  )
  for (const content of [
    '@media print { @app.get @types/node @用户名 } @../private @.git/config me@example.org',
    '/usr/local/bin/demo',
    '!echo hello',
    '/not-a-command arguments'
  ]) {
    const message = { type: 'user', uuid: 'id', message: { role: 'user', content } }
    expect(await wire.input(message)).toEqual(message)
  }
})

it('includes safe file and directory contents but only describes binary and oversized files', async () => {
  await mkdir(join(cwd, 'docs'))
  await writeFile(join(cwd, 'docs', 'read me.md'), '@media and /examples')
  await writeFile(join(cwd, 'data.bin'), Buffer.from('hidden\0bytes'))
  await writeFile(join(cwd, 'large'), Buffer.alloc(3 * 1024 * 1024 + 1, 65))
  const expanded = await localPrompt(
    cwd,
    'claude'
  )('@docs @"docs/read me.md" @data.bin @large @missing')
  expect(expanded).toContain('read me.md\n</directory>')
  expect(expanded).toContain('@media and /examples')
  expect(expanded).toContain('data.bin')
  expect(expanded).toContain('binary')
  expect(expanded).toContain('large file')
  expect(expanded).not.toContain('hidden')
  expect(expanded).toContain('@missing')
  expect(expanded.length).toBeLessThan(1024)
})

it('expands only local macros, without interpreting commands or file mentions in the template', async () => {
  await mkdir(join(cwd, '.claude', 'commands', 'team'), { recursive: true })
  await writeFile(join(cwd, 'secret'), 'never attach this')
  await writeFile(
    join(cwd, '.claude', 'commands', 'team', 'review.md'),
    '---\ndescription: Check\n---\nReview $ARGUMENTS[0] with $1. @secret !echo test'
  )
  expect(await localPrompt(cwd, 'claude')('/team:review code tests')).toBe(
    'Review code with tests. @secret !echo test'
  )
  await writeFile(join(folder, 'SKILL.md'), 'Draft $ARGUMENTS')
  const catalog = { home: folder, skills: [{ name: 'fiction', path: join(folder, 'SKILL.md') }] }
  expect(await localPrompt(cwd, 'claude', catalog)('/fiction stars')).toBe('Draft stars')
  expect(await localPrompt(cwd, 'codex', catalog)('$fiction stars')).toBe('Draft stars')
})

it('accepts committed Codex paste images but rejects other files outside the worktree', async () => {
  const root = join(await realpath(folder), 'uploads')
  const upload = join(root, 'dc6dc3b6-255a-44a8-8749-1f8478da8e33')
  await mkdir(upload, { recursive: true })
  const png = Buffer.from('89504e470d0a1a0a', 'hex')
  const image = join(upload, 'paste.png')
  const privateFile = join(folder, 'private.png')
  const partial = join(upload, '.upload.part')
  const link = join(upload, 'link.png')
  for (const path of [image, privateFile, partial]) {
    await writeFile(path, png)
  }
  await symlink(privateFile, link)
  const errors: unknown[] = []
  const wire = codexWire(
    '',
    cwd,
    (m) => errors.push(m),
    () => {},
    undefined,
    root
  )
  await wire.input({ id: 1, method: 'initialize' })
  await wire.input({ method: 'initialized' })
  await wire.input({ id: 2, method: 'thread/start' })
  wire.output({ id: 2, result: { thread: { id: 'thread' } } })
  const send = (path: string) =>
    wire.input({
      id: 3,
      method: 'turn/start',
      params: { threadId: 'thread', input: [{ type: 'localImage', path }] }
    })
  expect(await send(image)).toMatchObject({
    params: { input: [{ type: 'image', url: 'data:image/png;base64,' + png.toString('base64') }] }
  })
  for (const path of [privateFile, partial, link]) {
    expect(await send(path)).toBeUndefined()
  }
  expect(errors).toHaveLength(3)
})
