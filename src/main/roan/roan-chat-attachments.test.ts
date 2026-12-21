import { createHash } from 'node:crypto'
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  removeChatAttachment,
  safeFileName,
  saveChatOutput,
  scrubMessage,
  uploadChatAttachment
} from './roan-chat-attachments'
import { clearChatDrafts } from './roan-chat-drafts'
import { submitTask } from './roan-client'
import { reviewOwner } from './roan-review-comments'

// 全部为合成数据：假调度中心、假存储、假账号；不读取任何真实凭据或会话。
const BASE = 'https://scheduler.example.invalid'
const STORE = 'https://storage.example.invalid'

const mock = vi.hoisted(() => ({
  key: 'synthetic-key-aaaaaaaaaaaa',
  email: 'alice@example.invalid' as string | undefined
}))

vi.mock('electron', () => ({
  app: { getPath: () => 'memory' },
  BrowserWindow: { getAllWindows: () => [] }
}))
vi.mock('./roan-settings', () => ({
  readRoanSettings: () => ({ baseUrl: 'https://scheduler.example.invalid' }),
  resolveRoanBaseUrl: () => 'https://scheduler.example.invalid',
  writeRoanSettings: (patch: object) => ({ baseUrl: 'https://scheduler.example.invalid', ...patch }),
  normalizeRoanBaseUrl: (url: string) => ({ ok: true, url })
}))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () =>
    mock.key ? { source: 'keychain', key: mock.key, email: mock.email } : { source: 'none', key: null },
  saveRoanKey: async () => undefined,
  deleteRoanKey: async () => undefined,
  redactKey: (text: string, key: string | null) => (key ? text.split(key).join('[redacted]') : text)
}))

type Call = { method: string; url: string; headers: Record<string, string>; body?: unknown }
type Att = {
  id: string
  task_id: string
  role: string
  name: string
  size: number
  mime: string
  sha256: string
  status: string
  bytes?: Uint8Array
  parts?: Map<number, Uint8Array>
  multipart: boolean
}

const server = {
  calls: [] as Call[],
  projects: ['p-chat', 'p-other'],
  partSize: 0,
  seq: 0,
  attachments: new Map<string, Att>(),
  tasks: new Map<string, Record<string, unknown>>(),
  /** 存储故障注入：返回 Response 或抛出（断线）；undefined 表示正常处理。 */
  storageFault: null as null | ((call: Call, n: number) => Response | 'drop' | undefined),
  storageHits: 0,
  createFault: null as null | Response | 'drop',
  linkEpoch: 0
}

function hex(n: number): string {
  return n.toString(16).padStart(16, '0')
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' }
  })
}

function headersOf(init?: RequestInit): Record<string, string> {
  const out: Record<string, string> = {}
  new Headers(init?.headers).forEach((v, k) => {
    out[k.toLowerCase()] = v
  })
  return out
}

function sha(bytes: Uint8Array): string {
  return createHash('sha256').update(bytes).digest('hex')
}

function addOutput(taskId: string, name: string, bytes: Uint8Array, extra: Partial<Att> = {}): Att {
  const a: Att = {
    id: 'a_' + hex(++server.seq + 0xf000),
    task_id: taskId,
    role: 'output',
    name,
    size: bytes.byteLength,
    mime: 'text/plain',
    sha256: sha(bytes),
    status: 'ready',
    bytes,
    multipart: false,
    ...extra
  }
  server.attachments.set(a.id, a)
  return a
}

function view(a: Att): Record<string, unknown> {
  const v: Record<string, unknown> = {
    id: a.id,
    task_id: a.task_id,
    role: a.role,
    name: a.name,
    size: a.size,
    mime: a.mime,
    sha256: a.sha256,
    status: a.status
  }
  if (a.status === 'ready' && a.role === 'output') {
    v.url = `${STORE}/get/${a.id}?e=${server.linkEpoch}&X-Amz-Signature=secret`
    v.download_url = `${STORE}/dl/${a.id}?e=${server.linkEpoch}&X-Amz-Signature=secret`
  }
  return v
}

async function storage(call: Call, body: Uint8Array | undefined): Promise<Response> {
  server.storageHits++
  const fault = server.storageFault?.(call, server.storageHits)
  if (fault === 'drop') {
    throw new TypeError('fetch failed: socket hang up ' + call.url)
  }
  if (fault) {
    return fault
  }
  const url = new URL(call.url)
  const [, kind, id] = url.pathname.split('/')
  const a = server.attachments.get(id)
  if (!a) {
    return new Response('no', { status: 404 })
  }
  if (call.method === 'PUT' && kind === 'put') {
    a.bytes = body
    return new Response(null, { status: 200, headers: { ETag: '"single"' } })
  }
  if (call.method === 'PUT' && kind === 'part') {
    const n = Number(url.searchParams.get('partNumber'))
    a.parts!.set(n, body!)
    return new Response(null, { status: 200, headers: { ETag: `"etag-${n}"` } })
  }
  if (call.method === 'GET' && (kind === 'dl' || kind === 'get')) {
    if (Number(url.searchParams.get('e')) !== server.linkEpoch) {
      return new Response('expired', { status: 403 })
    }
    return new Response(a.bytes ? a.bytes.slice() : null, { status: 200 })
  }
  return new Response('bad', { status: 400 })
}

async function rest(call: Call): Promise<Response> {
  const url = new URL(call.url)
  const path = url.pathname
  const body = (call.body ?? {}) as Record<string, unknown>
  if (call.headers.authorization !== `Bearer ${mock.key}`) {
    return json({ detail: { error_code: 'UNAUTHORIZED' } }, 401)
  }
  if (call.method === 'GET' && path === '/v1/projects') {
    return json({ projects: server.projects.map((name) => ({ name, display_name: name })) })
  }
  if (call.method === 'POST' && path === '/v1/attachments') {
    if (server.createFault === 'drop') {
      throw new TypeError('fetch failed')
    }
    if (server.createFault) {
      return server.createFault
    }
    const draft = (body.draft_id as string | undefined) ?? 't_' + hex(++server.seq)
    const multipart = server.partSize > 0 && (body.size as number) > server.partSize
    const a: Att = {
      id: 'a_' + hex(++server.seq),
      task_id: draft,
      role: 'input',
      name: body.name as string,
      size: body.size as number,
      mime: body.mime as string,
      sha256: body.sha256 as string,
      status: 'uploading',
      multipart,
      parts: new Map()
    }
    server.attachments.set(a.id, a)
    const upload = multipart
      ? {
          multipart: true,
          part_size: server.partSize,
          parts: Math.ceil(a.size / server.partSize),
          expires_in: 900
        }
      : {
          method: 'PUT',
          url: `${STORE}/put/${a.id}?X-Amz-Signature=secret`,
          headers: { 'Content-Type': a.mime },
          expires_in: 900
        }
    return json({ ...view(a), upload }, 201)
  }
  const m = path.match(/^\/v1\/attachments\/(a_[0-9a-f]{16})(\/parts|\/complete)?$/)
  if (m) {
    const a = server.attachments.get(m[1])
    if (!a || a.status === 'deleted') {
      return json({ detail: { error_code: 'NOT_FOUND' } }, 404)
    }
    if (call.method === 'DELETE' && !m[2]) {
      if (server.tasks.has(a.task_id)) {
        return json({ detail: { error_code: 'ALREADY_SUBMITTED' } }, 409)
      }
      a.status = 'deleted'
      return json({ ok: true })
    }
    if (m[2] === '/parts') {
      const numbers = body.numbers as number[]
      return json({
        urls: Object.fromEntries(
          numbers.map((n) => [
            String(n),
            `${STORE}/part/${a.id}?partNumber=${n}&uploadId=u&X-Amz-Signature=secret`
          ])
        ),
        expires_in: 900
      })
    }
    if (m[2] === '/complete') {
      if (a.multipart) {
        const parts = (body.parts as { n: number; etag: string }[]) ?? []
        const total = Math.ceil(a.size / server.partSize)
        if (parts.length !== total || parts.some((p, i) => p.n !== i + 1 || p.etag !== `"etag-${p.n}"`)) {
          return json({ detail: { error_code: 'BAD_PARTS' } }, 400)
        }
        const all = [...a.parts!.entries()].sort((x, y) => x[0] - y[0]).map(([, b]) => Buffer.from(b))
        a.bytes = new Uint8Array(Buffer.concat(all))
      }
      if (!a.bytes || a.bytes.byteLength !== a.size || sha(a.bytes) !== a.sha256) {
        return json({ detail: { error_code: 'SIZE_MISMATCH', error_msg: 'storage has 0 bytes' } }, 409)
      }
      a.status = 'ready'
      return json(view(a))
    }
  }
  if (call.method === 'POST' && path === '/v1/tasks') {
    const ids = (body.attachments as string[] | undefined) ?? []
    const rows = ids.map((id) => server.attachments.get(id))
    if (rows.some((r) => !r || r.status !== 'ready')) {
      return json({ detail: { error_code: 'ATTACHMENT_NOT_READY' } }, 400)
    }
    const id = rows[0]?.task_id ?? 't_' + hex(++server.seq)
    const task = {
      id, status: 'queued', kind: 'run', continued_from: body.continue_from ?? null,
      project: body.project, prompt: body.prompt
    }
    server.tasks.set(id, task)
    return json({ ...task, created: true }, 201)
  }
  const t = path.match(/^\/v1\/tasks\/([\w-]+)$/)
  if (call.method === 'GET' && t) {
    const task = server.tasks.get(t[1])
    if (!task) {
      return json({ detail: { error_code: 'NOT_FOUND' } }, 404)
    }
    const attachments = [...server.attachments.values()]
      .filter((a) => a.task_id === t[1] && a.status !== 'deleted')
      .map(view)
    return json({ ...task, attachments })
  }
  return json({ detail: { error_code: 'NOT_FOUND' } }, 404)
}

let dir = ''
let picked: string | undefined
let dialogNames: string[] = []
const choose = async (name: string): Promise<string | undefined> => {
  dialogNames.push(name)
  return picked
}

function owner(email = mock.email): string {
  return reviewOwner(BASE, email) as string
}

function bytesOf(text: string): Uint8Array {
  return new TextEncoder().encode(text)
}

function storageCalls(): Call[] {
  return server.calls.filter((c) => c.url.startsWith(STORE))
}

function restCalls(method: string, prefix: string): Call[] {
  return server.calls.filter(
    (c) => c.url.startsWith(BASE) && c.method === method && new URL(c.url).pathname.startsWith(prefix)
  )
}

function creates(): Call[] {
  return server.calls.filter(
    (c) => c.method === 'POST' && c.url.startsWith(BASE) && new URL(c.url).pathname === '/v1/attachments'
  )
}

/** 任何返回值都不得包含临时链接、签名参数或密钥。 */
function expectClean(result: unknown): void {
  const text = JSON.stringify(result)
  expect(text).not.toContain('://')
  expect(text).not.toContain('X-Amz')
  expect(text).not.toContain(mock.key || 'synthetic-key')
}

async function upload(
  text: string,
  extra: Partial<Parameters<typeof uploadChatAttachment>[0]> = {}
): Promise<Awaited<ReturnType<typeof uploadChatAttachment>>> {
  const out = await uploadChatAttachment({
    expectedOwner: owner(),
    project: 'p-chat',
    name: 'notes.txt',
    mime: 'text/plain',
    bytes: bytesOf(text),
    ...extra
  })
  expectClean(out)
  return out
}

beforeEach(async () => {
  clearChatDrafts()
  mock.key = 'synthetic-key-aaaaaaaaaaaa'
  mock.email = 'alice@example.invalid'
  Object.assign(server, {
    calls: [],
    projects: ['p-chat', 'p-other'],
    partSize: 0,
    seq: 0,
    attachments: new Map(),
    tasks: new Map(),
    storageFault: null,
    storageHits: 0,
    createFault: null,
    linkEpoch: 0
  })
  dir = await mkdtemp(join(tmpdir(), 'roan-chat-test-'))
  picked = join(dir, 'saved.txt')
  dialogNames = []
  vi.stubEnv('ROAN_SCHEDULER_URL', '')
  vi.stubGlobal('fetch', async (input: string | URL, init?: RequestInit) => {
    const url = String(input)
    const headers = headersOf(init)
    const raw = init?.body
    const method = (init?.method ?? 'GET').toUpperCase()
    const call: Call = { method, url, headers }
    if (url.startsWith(STORE)) {
      server.calls.push(call)
      return storage(call, raw instanceof Uint8Array ? new Uint8Array(raw) : undefined)
    }
    call.body = typeof raw === 'string' ? JSON.parse(raw) : undefined
    server.calls.push(call)
    return rest(call)
  })
})

afterEach(async () => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  await rm(dir, { recursive: true, force: true })
})

it('carries an image from the renderer draft through upload, removal and continuation', async () => {
  const api = { uploadChatAttachment, removeChatAttachment, submitTask }
  // Load the pure renderer state machine only in Vitest. It belongs to the web TS project.
  type Item = { id?: string }
  type Draft = {
    edit(prompt: string): void
    upload(bridge: typeof api, files: File[], current: () => boolean): Promise<void>
    snapshot(): { items: Item[] }
    remove(bridge: typeof api, item: Item): Promise<void>
    send(bridge: typeof api, key: () => string): Promise<{ id: string } | undefined>
  }
  const { ChatDraft } = await vi.importActual<{
    ChatDraft: new (scope: { project: string; expectedOwner: string }, parent: string) => Draft
  }>('../../renderer/src/components/roan/project-chat')
  const parent = 't_000000000000abcd'
  const draft = new ChatDraft({ project: 'p-chat', expectedOwner: owner() }, parent)
  const png = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
    'base64'
  )
  draft.edit('请分析这张附图')
  await draft.upload(api, [
    new File([png], '附图.png', { type: 'image/png' }),
    new File(['extra'], '补充.txt')
  ], () => true)
  expect(creates()[0].body).toMatchObject({
    name: '附图.png', mime: 'image/png', size: png.length, sha256: sha(png)
  })
  const [photo, other] = draft.snapshot().items
  expectClean(draft.snapshot())
  const draftId = server.attachments.get(photo.id!)!.task_id
  expect(creates()[1].body).toMatchObject({ draft_id: draftId })
  await draft.remove(api, other)
  const sent = await draft.send(api, () => 'synthetic-idempotency-key')
  expect(sent?.id).toBe(draftId)
  expect(restCalls('POST', '/v1/tasks')[0].body).toMatchObject({
    project: 'p-chat', prompt: '请分析这张附图', attachments: [photo.id],
    continue_from: parent, idempotency_key: 'synthetic-idempotency-key'
  })
  expect(draft.snapshot().items).toEqual([])
})

describe('uploadChatAttachment', () => {
  it('registers, uploads straight to the signed URL without platform identity, and completes', async () => {
    const out = await upload('hello roan')
    expect(out.ok).toBe(true)
    expect(out.id).toMatch(/^a_[0-9a-f]{16}$/)
    expect(out.draftId).toMatch(/^t_[0-9a-f]{16}$/)
    const create = creates()[0]
    expect(create.body).toEqual({
      name: 'notes.txt',
      size: 10,
      sha256: sha(bytesOf('hello roan')),
      mime: 'text/plain'
    })
    const puts = storageCalls()
    expect(puts).toHaveLength(1)
    expect(puts[0].method).toBe('PUT')
    expect(puts[0].headers.authorization).toBeUndefined()
    expect(puts[0].headers.cookie).toBeUndefined()
    expect(puts[0].headers['content-type']).toBe('text/plain')
    expect(restCalls('POST', `/v1/attachments/${out.id}/complete`)[0].body).toEqual({ parts: null })
  })

  it('adds several files to one draft and submits them with the prompt', async () => {
    const first = await upload('one')
    const second = await upload('two', { name: 'b.md', draftId: first.draftId })
    expect(second.ok).toBe(true)
    expect(second.draftId).toBe(first.draftId)
    expect(creates()[1].body).toMatchObject({ draft_id: first.draftId })
    const res = await submitTask({
      expectedOwner: owner(),
      prompt: '看看附件',
      project: 'p-chat',
      attachments: [first.id as string, second.id as string, first.id as string]
    })
    expect(res.ok).toBe(true)
    const post = restCalls('POST', '/v1/tasks')[0]
    expect((post.body as Record<string, unknown>).attachments).toEqual([first.id, second.id])
    expect(res.task?.id).toBe(first.draftId)
  })

  it('forwards attachments on a continued turn and keeps text-only submits unchanged', async () => {
    const plain = await submitTask({ expectedOwner: owner(), prompt: '只有文字', project: 'p-chat' })
    expect(plain.ok).toBe(true)
    const plainBody = restCalls('POST', '/v1/tasks')[0].body as Record<string, unknown>
    expect('attachments' in plainBody).toBe(false)
    const empty = await submitTask({ prompt: '空附件', project: 'p-chat', attachments: [] })
    expect(empty.ok).toBe(true)
    expect('attachments' in (restCalls('POST', '/v1/tasks')[1].body as object)).toBe(false)

    const file = await upload('follow-up')
    const next = await submitTask({
      expectedOwner: owner(),
      prompt: '接着做',
      project: 'p-chat',
      continueFrom: plain.task?.id,
      attachments: [file.id as string]
    })
    expect(next.ok).toBe(true)
    expect(restCalls('POST', '/v1/tasks')[2].body).toMatchObject({
      continue_from: plain.task?.id,
      attachments: [file.id]
    })
  })

  it('uploads big files in parts, re-granting a part URL after a dropped connection', async () => {
    server.partSize = 4
    server.storageFault = (call, n) => (n === 2 ? 'drop' : undefined)
    const out = await upload('0123456789')
    expect(out.ok).toBe(true)
    const puts = storageCalls()
    expect(puts.map((c) => new URL(c.url).searchParams.get('partNumber'))).toEqual([
      '1',
      '2',
      '2',
      '3'
    ])
    expect(puts.every((c) => c.headers.authorization === undefined)).toBe(true)
    const complete = restCalls('POST', `/v1/attachments/${out.id}/complete`)[0]
    expect(complete.body).toEqual({
      parts: [
        { n: 1, etag: '"etag-1"' },
        { n: 2, etag: '"etag-2"' },
        { n: 3, etag: '"etag-3"' }
      ]
    })
    expect(restCalls('POST', `/v1/attachments/${out.id}/parts`).length).toBe(2)
  })

  it('gives up after repeated storage failures, withdraws the upload and hides the link', async () => {
    server.storageFault = () => new Response('boom', { status: 500 })
    const out = await upload('x')
    expect(out).toMatchObject({ ok: false, errorCode: 'UPLOAD_FAILED' })
    expect(storageCalls()).toHaveLength(3)
    expect(restCalls('DELETE', '/v1/attachments/')).toHaveLength(1)
    expect(restCalls('POST', '/v1/attachments/').filter((c) => c.url.endsWith('/complete'))).toHaveLength(0)
  })

  it('reports an expired single upload URL without retrying it', async () => {
    server.storageFault = () => new Response('expired', { status: 403 })
    const out = await upload('x')
    expect(out).toMatchObject({ ok: false, errorCode: 'UPLOAD_LINK_EXPIRED' })
    expect(storageCalls()).toHaveLength(1)
  })

  it('maps scheduler refusals and network loss to clean errors', async () => {
    server.createFault = json(
      { detail: { error_code: 'TOO_LARGE', error_msg: `max 1 MB see ${STORE}/x?X-Amz-Signature=s` } },
      413
    )
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'TOO_LARGE' })
    server.createFault = json({ detail: { error_code: 'WEIRD', error_msg: `see ${STORE}/y?sig=1` } }, 500)
    const weird = await upload('x')
    expect(weird).toMatchObject({ ok: false, errorCode: 'WEIRD' })
    server.createFault = 'drop'
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'NETWORK_ERROR' })
  })

  it('refuses another account, an unknown project and a draft of another project', async () => {
    const stale = await upload('x', { expectedOwner: owner('bob@example.invalid') })
    expect(stale).toMatchObject({ ok: false, errorCode: 'ROAN_ACCOUNT_CHANGED' })
    const missing = await upload('x', { project: 'p-none' })
    expect(missing).toMatchObject({ ok: false, errorCode: 'PROJECT_NOT_FOUND' })
    expect(creates()).toHaveLength(0)

    const first = await upload('x')
    const crossed = await upload('y', { project: 'p-other', draftId: first.draftId })
    expect(crossed).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    const forged = await upload('y', { draftId: 't_' + 'f'.repeat(16) })
    expect(forged).toMatchObject({ ok: false, errorCode: 'BAD_DRAFT' })
    const traversal = await upload('y', { draftId: '../t_1' })
    expect(traversal).toMatchObject({ ok: false, errorCode: 'BAD_DRAFT' })
    expect(creates()).toHaveLength(1)

    mock.key = ''
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'ROAN_NOT_LOGGED_IN' })
  })

  it('rejects malformed renderer input before any request', async () => {
    const bad = await uploadChatAttachment({
      expectedOwner: owner(),
      project: 'p-chat',
      name: 'a.txt',
      mime: 'text/plain',
      bytes: 'not bytes' as unknown as Uint8Array
    })
    expect(bad).toMatchObject({ ok: false, errorCode: 'BAD_REQUEST' })
    expect(server.calls).toHaveLength(0)
  })

  it('strips directories from the reported name', async () => {
    await upload('x', { name: '../../etc/passwd' })
    expect((creates()[0].body as { name: string }).name).toBe('passwd')
  })
})

describe('submitTask with attachments', () => {
  it('blocks ids of another project, another account, unknown ids and mixed drafts', async () => {
    const a = await upload('a')
    const b = await upload('b')
    const wrongProject = await submitTask({
      expectedOwner: owner(),
      prompt: 'p',
      project: 'p-other',
      attachments: [a.id as string]
    })
    expect(wrongProject).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    const mixed = await submitTask({
      expectedOwner: owner(),
      prompt: 'p',
      project: 'p-chat',
      attachments: [a.id as string, b.id as string]
    })
    expect(mixed).toMatchObject({ ok: false, errorCode: 'BAD_DRAFT' })
    const unknown = await submitTask({
      expectedOwner: owner(),
      prompt: 'p',
      project: 'p-chat',
      attachments: ['a_' + '0'.repeat(16)]
    })
    expect(unknown).toMatchObject({ ok: false, errorCode: 'UNKNOWN_ATTACHMENT' })
    const malformed = await submitTask({
      prompt: 'p',
      project: 'p-chat',
      attachments: ['https://evil.example.invalid/x']
    })
    expect(malformed).toMatchObject({ ok: false, errorCode: 'BAD_ATTACHMENTS' })

    mock.email = 'bob@example.invalid'
    const switched = await submitTask({
      expectedOwner: owner(),
      prompt: 'p',
      project: 'p-chat',
      attachments: [a.id as string]
    })
    expect(switched).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    const oldOwner = await submitTask({
      expectedOwner: owner('alice@example.invalid'),
      prompt: 'p',
      project: 'p-chat',
      attachments: [a.id as string]
    })
    expect(oldOwner).toMatchObject({ ok: false, errorCode: 'ROAN_ACCOUNT_CHANGED' })
    expect(restCalls('POST', '/v1/tasks')).toHaveLength(0)
  })
})

describe('removeChatAttachment', () => {
  it('removes a draft file, then refuses to submit it; submitted files stay', async () => {
    const a = await upload('a')
    const removed = await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: a.id as string })
    expect(removed).toEqual({ ok: true })
    expect(restCalls('DELETE', `/v1/attachments/${a.id}`)).toHaveLength(1)
    const res = await submitTask({ prompt: 'p', project: 'p-chat', attachments: [a.id as string] })
    expect(res).toMatchObject({ ok: false, errorCode: 'UNKNOWN_ATTACHMENT' })

    const b = await upload('b')
    expect((await submitTask({ prompt: 'p', project: 'p-chat', attachments: [b.id as string] })).ok).toBe(true)
    const late = await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: b.id as string })
    expect(late).toMatchObject({ ok: false, errorCode: 'ALREADY_SUBMITTED' })
    const more = await upload('c', { draftId: b.draftId })
    expect(more).toMatchObject({ ok: false, errorCode: 'ALREADY_SUBMITTED' })
  })

  it('refuses another project or account and unknown ids without calling the scheduler', async () => {
    const a = await upload('a')
    const other = await removeChatAttachment({ expectedOwner: owner(), project: 'p-other', id: a.id as string })
    expect(other).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    mock.email = 'bob@example.invalid'
    const bob = await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: a.id as string })
    expect(bob).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    const forged = await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: '../a' })
    expect(forged).toMatchObject({ ok: false, errorCode: 'UNKNOWN_ATTACHMENT' })
    expect(restCalls('DELETE', '/v1/attachments/')).toHaveLength(0)
  })

  it('treats a file the scheduler already reaped as removed', async () => {
    const a = await upload('a')
    server.attachments.get(a.id as string)!.status = 'deleted'
    expect(await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: a.id as string })).toEqual({
      ok: true
    })
  })
})

describe('saveChatOutput', () => {
  function task(id = 't_' + 'c'.repeat(16), project = 'p-chat'): string {
    server.tasks.set(id, { id, status: 'succeeded', project })
    return id
  }

  it('saves an authorised output to the dialog-chosen path, verified and without platform identity', async () => {
    const taskId = task()
    const out = addOutput(taskId, '../../report.md', bytesOf('# report'))
    const res = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
    expect(res).toEqual({ ok: true })
    expect(dialogNames).toEqual(['report.md'])
    expect(await readFile(picked as string, 'utf8')).toBe('# report')
    const gets = storageCalls()
    expect(gets).toHaveLength(1)
    expect(gets[0].url).toContain('/dl/')
    expect(gets[0].headers.authorization).toBeUndefined()
    expect(await readdir(dir)).toEqual(['saved.txt'])
  })

  it('refreshes an expired download link once', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', bytesOf('fresh'))
    let fetched = 0
    server.storageFault = (call) => {
      if (call.method === 'GET' && fetched++ === 0) {
        server.linkEpoch++ // 第一次取到的链接已过期
      }
      return undefined
    }
    const res = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
    expect(res).toEqual({ ok: true })
    expect(restCalls('GET', `/v1/tasks/${taskId}`)).toHaveLength(2)
    expect(await readFile(picked as string, 'utf8')).toBe('fresh')
  })

  it('reports a link that stays expired or a dropped connection, leaving nothing behind', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', bytesOf('x'))
    server.storageFault = () => new Response('gone', { status: 410 })
    const res = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
    expect(res).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_EXPIRED' })
    expectClean(res)
    server.storageFault = () => 'drop'
    const dropped = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
    expect(dropped).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_EXPIRED' })
    expectClean(dropped)
    expect(await readdir(dir)).toEqual([])
  })

  it('refuses content that does not match the record and keeps an existing file', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', bytesOf('genuine'))
    out.bytes = bytesOf('tampered')
    await writeFile(picked as string, 'keep me')
    const res = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
    expect(res).toMatchObject({ ok: false, errorCode: 'DOWNLOAD_MISMATCH' })
    expect(await readFile(picked as string, 'utf8')).toBe('keep me')
    expect(await readdir(dir)).toEqual(['saved.txt'])
  })

  it('checks project, role, readiness and account before opening the dialog', async () => {
    const taskId = task()
    const out = addOutput(taskId, 'r.txt', bytesOf('x'))
    const input = addOutput(taskId, 'in.txt', bytesOf('x'), { role: 'input' })
    const pending = addOutput(taskId, 'p.txt', bytesOf('x'), { status: 'uploading' })
    const otherTask = task('t_' + 'd'.repeat(16), 'p-other')
    const foreign = addOutput(otherTask, 'f.txt', bytesOf('x'))
    const cases: [Parameters<typeof saveChatOutput>[0], string][] = [
      [{ expectedOwner: owner(), project: 'p-other', taskId, id: out.id }, 'PROJECT_MISMATCH'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: input.id }, 'OUTPUT_NOT_FOUND'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: pending.id }, 'OUTPUT_NOT_READY'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId, id: foreign.id }, 'OUTPUT_NOT_FOUND'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId: otherTask, id: foreign.id }, 'PROJECT_MISMATCH'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId: 't_' + 'e'.repeat(16), id: out.id }, 'TASK_NOT_FOUND'],
      [{ expectedOwner: owner(), project: 'p-chat', taskId: '../../x', id: out.id }, 'OUTPUT_NOT_FOUND'],
      [{ expectedOwner: owner('bob@example.invalid'), project: 'p-chat', taskId, id: out.id }, 'ROAN_ACCOUNT_CHANGED']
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
    const out = addOutput(taskId, 'r.txt', bytesOf('x'))
    picked = undefined
    const cancelled = await saveChatOutput({ expectedOwner: owner(), project: 'p-chat', taskId, id: out.id }, choose)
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

describe('helpers', () => {
  it('scrubs links and signatures from messages', () => {
    expect(scrubMessage(`failed ${STORE}/a?X-Amz-Signature=abc now`, 'x')).toBe('failed [链接已隐藏] now')
    expect(scrubMessage('token=abc&ok', 'x')).toBe('[已隐藏]&ok')
    expect(scrubMessage('', 'fallback')).toBe('fallback')
  })

  it('makes safe default file names', () => {
    expect(safeFileName('..\\..\\a<b>.txt')).toBe('a_b_.txt')
    expect(safeFileName('...')).toBe('file')
    expect(safeFileName('.env')).toBe('env')
  })
})
