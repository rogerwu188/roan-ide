import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  type Call,
  server,
  json,
  headersOf,
  addOutput,
  view,
  storage,
  STORE
} from './roan-chat-storage.test-fixture'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DownloadJournal } from './roan-download-journal'
import { saveChatOutput } from './roan-chat-attachments'
import { previewChatOutput } from './roan-output-preview'
import { reviewOwner } from './roan-review-comments'

// 全部为合成数据：假调度中心、假存储、假账号。
const BASE = 'https://scheduler.example.invalid'

const mock = vi.hoisted(() => ({ key: 'synthetic-key-aaaaaaaaaaaa', email: '' }))

vi.mock('electron', () => ({
  app: { getPath: () => 'memory' },
  BrowserWindow: { getAllWindows: () => [] }
}))
vi.mock('./roan-settings', () => ({
  readRoanSettings: () => ({ baseUrl: 'https://scheduler.example.invalid' }),
  resolveRoanBaseUrl: () => 'https://scheduler.example.invalid',
  writeRoanSettings: (patch: object) => patch,
  normalizeRoanBaseUrl: (url: string) => ({ ok: true, url })
}))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () => ({ source: 'keychain', key: mock.key, email: mock.email }),
  saveRoanKey: async () => undefined,
  deleteRoanKey: async () => undefined,
  redactKey: (text: string) => text.split(mock.key).join('[redacted]')
}))

const encode = (text: string) => new TextEncoder().encode(text)
function owner(email = mock.email) {
  const id = reviewOwner(BASE, email)
  if (!id) {
    throw new Error('Test account has no owner')
  }
  return id
}
const storageCalls = () => server.calls.filter((call) => call.url.startsWith(STORE))

function expectClean(result: unknown): void {
  const text = JSON.stringify(result)
  expect(text).not.toContain('://')
  expect(text).not.toContain('X-Amz')
  expect(text).not.toContain(mock.key)
}

function rest(call: Call): Response {
  if (call.headers.authorization !== `Bearer ${mock.key}`) {
    return json({ detail: { error_code: 'UNAUTHORIZED' } }, 401)
  }
  const path = new URL(call.url).pathname
  if (path === '/v1/projects') {
    return json({ projects: server.projects.map((name) => ({ name, display_name: name })) })
  }
  const task = server.tasks.get(path.replace('/v1/tasks/', ''))
  return task
    ? json({
        ...task,
        attachments: [...server.attachments.values()]
          .filter((a) => a.task_id === task.id && a.status !== 'deleted')
          .map(view)
      })
    : json({ detail: { error_code: 'NOT_FOUND' } }, 404)
}

beforeEach(() => {
  mock.email = 'alice@example.invalid'
  Object.assign(server, {
    calls: [],
    projects: ['p-chat', 'p-other'],
    seq: 0,
    attachments: new Map(),
    tasks: new Map(),
    storageFault: null,
    storageHits: 0,
    linkEpoch: 0
  })
  vi.stubEnv('ROAN_SCHEDULER_URL', '')
  vi.stubGlobal('fetch', async (input: string | URL, init?: RequestInit) => {
    const call: Call = {
      method: init?.method ?? 'GET',
      url: String(input),
      headers: headersOf(init)
    }
    server.calls.push(call)
    return call.url.startsWith(STORE) ? storage(call, undefined) : rest(call)
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('previewChatOutput', () => {
  const taskId = `t_${'c'.repeat(16)}`
  const png = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
    'base64'
  )
  const image = { mime: 'image/png' }

  beforeEach(() => {
    server.tasks.set(taskId, { id: taskId, status: 'succeeded', project: 'p-chat' })
  })

  function preview(id: string, extra: object = {}) {
    return previewChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id, ...extra })
  }

  it('returns verified image bytes without a link or identity', async () => {
    const out = addOutput(taskId, 'a.png', new Uint8Array(png), image)
    const res = await preview(out.id)
    expect(res).toEqual({ ok: true, mime: 'image/png', bytes: new Uint8Array(png) })
    expect(storageCalls()[0].headers.authorization).toBeUndefined()
  })

  it('never fetches files of another project, account or role, or files that are not images', async () => {
    const out = addOutput(taskId, 'a.png', new Uint8Array(png), image)
    const input = addOutput(taskId, 'b.png', new Uint8Array(png), { ...image, role: 'input' })
    const svg = addOutput(taskId, 'c.svg', encode('<svg/>'), { mime: 'image/svg+xml' })
    const other = addOutput(taskId, 'a.constructor', encode('text'))
    const huge = addOutput(taskId, 'd.png', new Uint8Array(png), { ...image, size: 21 * 1024 ** 2 })
    const results = [
      await preview(out.id, { project: 'p-other' }),
      await preview(out.id, { expectedOwner: owner('bob@example.invalid') }),
      await preview(input.id),
      await preview(svg.id),
      await preview(other.id),
      await preview(huge.id)
    ]
    expect(results.map((res) => res.errorCode)).toEqual([
      'PROJECT_MISMATCH',
      'ROAN_ACCOUNT_CHANGED',
      'OUTPUT_NOT_FOUND',
      'PREVIEW_UNAVAILABLE',
      'PREVIEW_UNAVAILABLE',
      'PREVIEW_UNAVAILABLE'
    ])
    results.forEach(expectClean)
    expect(storageCalls()).toHaveLength(0)
  })

  it('drops tampered bytes, failed reads and images of an account that was switched away', async () => {
    const tampered = addOutput(taskId, 'a.png', new Uint8Array(png), image)
    tampered.bytes = new Uint8Array(png)
    tampered.bytes[tampered.bytes.length - 1] ^= 1
    const fake = addOutput(taskId, 'b.png', encode('<script>'), image)
    const out = addOutput(taskId, 'c.png', new Uint8Array(png), image)
    const results = [await preview(tampered.id), await preview(fake.id)]
    server.storageFault = () => 'drop'
    results.push(await preview(out.id))
    server.storageFault = () => {
      mock.email = 'bob@example.invalid'
      return undefined
    }
    results.push(await preview(out.id))
    for (const res of results) {
      expect(res).toMatchObject({ ok: false, errorCode: 'PREVIEW_UNAVAILABLE' })
      expect(res.bytes).toBeUndefined()
      expectClean(res)
    }
  })
})

describe('saveChatOutput', () => {
  let dir: string
  let picked: string
  let dialogNames: string[]
  async function choose(name: string) {
    dialogNames.push(name)
    return picked
  }

  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), 'roan-chat-test-'))
    picked = join(dir, 'saved.txt')
    dialogNames = []
  })

  afterEach(async () => {
    await rm(dir, { recursive: true, force: true })
  })

  function task(id = `t_${'c'.repeat(16)}`, project = 'p-chat'): string {
    server.tasks.set(id, { id, status: 'succeeded', project })
    return id
  }

  it('saves an authorised output to the dialog-chosen path, verified and without platform identity', async () => {
    const taskId = task()
    const out = addOutput(taskId, '../../report.md', encode('# report'))
    const res = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      choose
    )
    expect(res).toEqual({ ok: true })
    expect(dialogNames).toEqual(['report.md'])
    expect(await readFile(picked, 'utf8')).toBe('# report')
    const gets = storageCalls()
    expect(gets).toHaveLength(1)
    expect(gets[0].url).toContain('/dl/')
    expect(gets[0].headers.authorization).toBeUndefined()
    expect(await readdir(dir)).toEqual(['saved.txt'])
  })

  it('keeps verified downloads private when the final account lookup times out', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('verified'))
    const input = { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }
    const journal = new DownloadJournal(dir, dir)
    const request = fetch
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (url === `${BASE}/v1/me`) {
        throw new DOMException('timeout', 'TimeoutError')
      }
      const response = await request(url, init)
      if (url.startsWith(STORE)) {
        mock.email = ''
      }
      return response
    })
    const save = () => journal.run(input, (job) => saveChatOutput(input, choose, job))
    expect(await save()).toMatchObject({ ok: false, errorCode: 'ACCOUNT_UNAVAILABLE' })
    expect(await readdir(dir)).not.toContain('saved.txt')
    expect(await journal.pending(input)).toHaveLength(1)
    mock.email = 'alice@example.invalid'
    expect(await save()).toEqual({ ok: true })
    expect(await readFile(picked, 'utf8')).toBe('verified')
    expect(storageCalls()).toHaveLength(1)
  })

  it('refuses a stale identity response if credentials changed during the final lookup', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('verified'))
    const input = { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }
    const journal = new DownloadJournal(dir, dir)
    const request = fetch
    const { key, email } = mock
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (url === `${BASE}/v1/me`) {
        mock.key = 'replacement'
        return json({ email })
      }
      const response = await request(url, init)
      if (url.startsWith(STORE)) {
        mock.email = ''
      }
      return response
    })
    try {
      const result = await journal.run(input, (job) => saveChatOutput(input, choose, job))
      expect(result).toMatchObject({ ok: false, errorCode: 'ROAN_ACCOUNT_CHANGED' })
      expect(await readdir(dir)).not.toContain('saved.txt')
      expect(await journal.pending(input)).toHaveLength(1)
    } finally {
      mock.key = key
    }
  })

  it('publishes concurrent authorized downloads without overwriting a file or escaping Downloads', async () => {
    const taskId = task()
    const out = addOutput(taskId, '../../report.md', encode('verified'))
    await writeFile(join(dir, 'report.md'), 'original')
    const saved: string[] = []
    const download = () =>
      saveChatOutput(
        { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
        {
          directory: dir,
          saved: (path) => saved.push(path)
        }
      )
    expect(await Promise.all([download(), download()])).toEqual([{ ok: true }, { ok: true }])
    expect(saved.sort()).toEqual([join(dir, 'report (1).md'), join(dir, 'report (2).md')])
    expect(await readFile(join(dir, 'report.md'), 'utf8')).toBe('original')
    for (const path of saved) {
      expect(await readFile(path, 'utf8')).toBe('verified')
    }
    expect(await readdir(dir)).toHaveLength(3)
  })

  it('refreshes an expired download link once', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('fresh'))
    let fetched = 0
    server.storageFault = (call) => {
      if (call.method === 'GET' && fetched++ === 0) {
        server.linkEpoch++ // 第一次取到的链接已过期
      }
      return undefined
    }
    const res = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      choose
    )
    expect(res).toEqual({ ok: true })
    expect(server.calls.filter((call) => call.url === `${BASE}/v1/tasks/${taskId}`)).toHaveLength(2)
    expect(await readFile(picked, 'utf8')).toBe('fresh')
  })

  it('reports a link that stays expired or a dropped connection, leaving nothing behind', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('x'))
    server.storageFault = () => new Response('gone', { status: 410 })
    const res = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      choose
    )
    expect(res).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_EXPIRED' })
    expectClean(res)
    server.storageFault = () => 'drop'
    const dropped = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      choose
    )
    expect(dropped).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_EXPIRED' })
    expectClean(dropped)
    expect(await readdir(dir)).toEqual([])
  })

  it('refuses content that does not match the record and keeps an existing file', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('genuine'))
    out.bytes = encode('tampered')
    await writeFile(picked, 'keep me')
    const res = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      choose
    )
    expect(res).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_MISMATCH' })
    expect(await readFile(picked, 'utf8')).toBe('keep me')
    expect(await readdir(dir)).toEqual(['saved.txt'])
  })

  it('checks project, role, readiness and account before opening the dialog', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('x'))
    const input = addOutput(taskId, 'in.txt', encode('x'), { role: 'input' })
    const pending = addOutput(taskId, 'p.txt', encode('x'), { status: 'uploading' })
    const otherTask = task(`t_${'d'.repeat(16)}`, 'p-other')
    const foreign = addOutput(otherTask, 'f.txt', encode('x'))
    const cases: [Parameters<typeof saveChatOutput>[0], string][] = [
      [{ expectedOwner: owner(), project: 'p-other', taskId, id: out.id }, 'PROJECT_MISMATCH'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: input.id }, 'OUTPUT_NOT_FOUND'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: pending.id }, 'OUTPUT_NOT_READY'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: foreign.id }, 'OUTPUT_NOT_FOUND'],
      [
        { expectedOwner: owner(), project: 'p-chat', taskId: otherTask, id: foreign.id },
        'PROJECT_MISMATCH'
      ],
      [
        { expectedOwner: owner(), project: 'p-chat', taskId: `t_${'e'.repeat(16)}`, id: out.id },
        'TASK_NOT_FOUND'
      ],
      [
        { expectedOwner: owner(), project: 'p-chat', taskId: '../../x', id: out.id },
        'OUTPUT_NOT_FOUND'
      ],
      [
        { expectedOwner: owner('bob@example.invalid'), project: 'p-chat', taskId, id: out.id },
        'ROAN_ACCOUNT_CHANGED'
      ]
    ]
    for (const [request, code] of cases) {
      const res = await saveChatOutput(request, choose)
      expect(res).toMatchObject({ ok: false, errorCode: code })
      expectClean(res)
    }
    expect(dialogNames).toEqual([])
    expect(storageCalls()).toHaveLength(0)
  })

  it('does nothing when the dialog is cancelled or the account changes meanwhile', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', encode('x'))
    const cancelled = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      async () => undefined
    )
    expect(cancelled).toMatchObject({ ok: false, errorCode: 'CANCELLED' })
    const switching = async (): Promise<string> => {
      mock.email = 'bob@example.invalid'
      return join(dir, 'x.txt')
    }
    const switched = await saveChatOutput(
      { expectedOwner: owner(), project: 'p-chat', taskId, id: out.id },
      switching
    )
    expect(switched).toMatchObject({ ok: false, errorCode: 'ROAN_ACCOUNT_CHANGED' })
    expect(storageCalls()).toHaveLength(0)
    expect(await readdir(dir)).toEqual([])
  })
})
