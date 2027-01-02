import {
  type Call,
  type Att,
  server,
  hex,
  json,
  headersOf,
  sha,
  addOutput,
  view,
  storage,
  STORE
} from './roan-chat-storage.test-fixture'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  copyChatInput,
  removeChatAttachment,
  safeFileName,
  scrubMessage,
  uploadChatAttachment
} from './roan-chat-attachments'
import { clearChatDrafts } from './roan-chat-drafts'
import { submitTask } from './roan-client'
import { reviewOwner } from './roan-review-comments'
import { trackTransfer } from './roan-transfer-progress'
import type { RoanTransferProgress } from '../../shared/roan/transfer-types'

// 全部为合成数据：假调度中心、假存储、假账号；不读取任何真实凭据或会话。
const BASE = 'https://scheduler.example.invalid'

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
  writeRoanSettings: (patch: object) => ({
    baseUrl: 'https://scheduler.example.invalid',
    ...patch
  }),
  normalizeRoanBaseUrl: (url: string) => ({ ok: true, url })
}))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () =>
    mock.key
      ? { source: 'keychain', key: mock.key, email: mock.email }
      : { source: 'none', key: null },
  saveRoanKey: async () => undefined,
  deleteRoanKey: async () => undefined,
  redactKey: (text: string, key: string | null) => (key ? text.split(key).join('[redacted]') : text)
}))

async function rest(call: Call): Promise<Response> {
  const url = new URL(call.url)
  const path = url.pathname
  const body = (call.body ?? {}) as Record<string, unknown>
  if (call.headers.authorization !== `Bearer ${mock.key}`) {
    return json({ detail: { error_code: 'UNAUTHORIZED' } }, 401)
  }
  if (call.method === 'GET' && path === '/v1/me') {
    return json({ name: 'alice', email: mock.email })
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
    const draft = (body.draft_id as string | undefined) ?? `t_${hex(++server.seq)}`
    const multipart = server.partSize > 0 && (body.size as number) > server.partSize
    const a: Att = {
      id: `a_${hex(++server.seq)}`,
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
        if (
          parts.length !== total ||
          parts.some((p, i) => p.n !== i + 1 || p.etag !== `"etag-${p.n}"`)
        ) {
          return json({ detail: { error_code: 'BAD_PARTS' } }, 400)
        }
        const all = [...a.parts!.entries()]
          .sort((x, y) => x[0] - y[0])
          .map(([, b]) => Buffer.from(b))
        a.bytes = new Uint8Array(Buffer.concat(all))
      }
      if (!a.bytes || a.bytes.byteLength !== a.size || sha(a.bytes) !== a.sha256) {
        return json(
          { detail: { error_code: 'SIZE_MISMATCH', error_msg: 'storage has 0 bytes' } },
          409
        )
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
    const parent = server.tasks.get(String(body.continue_from))
    if (body.append_if_active && parent?.status === 'running') {
      return json({
        ...parent,
        appended: true,
        addition: {
          id: 'follow-up',
          state: 'pending',
          prompt: body.prompt,
          attachments: rows.map((row) => view(row!))
        }
      })
    }
    const id = rows[0]?.task_id ?? `t_${hex(++server.seq)}`
    const task = {
      id,
      status: 'queued',
      kind: 'run',
      continued_from: body.continue_from ?? null,
      project: body.project,
      prompt: body.prompt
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
      .map((a) =>
        task.signedInputs && a.role === 'input'
          ? { ...view(a), download_url: view({ ...a, role: 'output' }).download_url }
          : view(a)
      )
    return json({ ...task, attachments })
  }
  return json({ detail: { error_code: 'NOT_FOUND' } }, 404)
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
    (c) =>
      c.url.startsWith(BASE) && c.method === method && new URL(c.url).pathname.startsWith(prefix)
  )
}

function creates(): Call[] {
  return server.calls.filter(
    (c) =>
      c.method === 'POST' && c.url.startsWith(BASE) && new URL(c.url).pathname === '/v1/attachments'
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

beforeEach(() => {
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

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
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
  const parent = ('t_' + String(1).padStart(16, '0'))
  const draft = new ChatDraft({ project: 'p-chat', expectedOwner: owner() }, parent)
  const png = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
    'base64'
  )
  draft.edit('请分析这张附图')
  await draft.upload(
    api,
    [new File([png], '附图.png', { type: 'image/png' }), new File(['extra'], '补充.txt')],
    () => true
  )
  expect(creates()[0].body).toMatchObject({
    name: '附图.png',
    mime: 'image/png',
    size: png.length,
    sha256: sha(png)
  })
  const [photo, other] = draft.snapshot().items
  expectClean(draft.snapshot())
  const draftId = server.attachments.get(photo.id!)!.task_id
  expect(creates()[1].body).toMatchObject({ draft_id: draftId })
  await draft.remove(api, other)
  const sent = await draft.send(api, () => 'synthetic-idempotency-key')
  expect(sent?.id).toBe(draftId)
  expect(restCalls('POST', '/v1/tasks')[0].body).toMatchObject({
    project: 'p-chat',
    prompt: '请分析这张附图',
    attachments: [photo.id],
    continue_from: parent,
    append_if_active: true,
    idempotency_key: 'synthetic-idempotency-key'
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
      mime: 'text/plain',
      part_size: 8 * 1024 * 1024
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
    const plain = await submitTask({
      expectedOwner: owner(),
      prompt: '只有文字',
      project: 'p-chat'
    })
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
    server.storageFault = (_call, n) => (n === 2 ? 'drop' : undefined)
    const out = await upload('0123456789')
    expect(out.ok).toBe(true)
    const puts = storageCalls()
    expect(puts.map((c) => new URL(c.url).searchParams.get('partNumber')).sort()).toEqual([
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

  async function tracked(text: string) {
    const events: RoanTransferProgress[] = []
    const sender = {
      isDestroyed: () => false,
      send: (_channel: string, event: RoanTransferProgress) => events.push({ ...event })
    }
    const out = await trackTransfer(sender as never, owner(), true, () => upload(text))
    return { out, events }
  }

  it.each([
    ['a single file', 0],
    ['parts', 4]
  ])(
    'confirms %s only once the scheduler accepts it, never going back after a drop',
    async (_name, partSize) => {
      server.partSize = partSize
      const dropped = partSize ? 2 : 1
      server.storageFault = (_call, n) => (n === dropped ? 'drop' : undefined)
      const { out, events } = await tracked('0123456789')
      expect(out.ok).toBe(true)
      expect(events.some((event) => event.offline)).toBe(true)
      const sizes = events.map((event) => event.bytes)
      expect(sizes).toEqual([...sizes].sort((a, b) => a - b))
      const last = events.pop()
      expect(last).toMatchObject({ bytes: 10, total: 10, confirmed: true, finished: true })
      expect(events.at(-1)).toMatchObject({ bytes: 10, total: 10 })
      expect(events.some((event) => event.confirmed)).toBe(false)
    }
  )

  it('waits for slow storage and scheduler acknowledgements without aborting or confirming early', async () => {
    vi.useFakeTimers()
    const deadline = vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms) => {
      const controller = new AbortController()
      setTimeout(() => controller.abort(), ms)
      return controller.signal
    })
    try {
      const request = fetch
      const aborted: boolean[] = []
      vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
        const response = await request(url, init)
        if (init.method === 'PUT' || url.endsWith('/complete')) {
          await vi.advanceTimersByTimeAsync(65_000)
          aborted.push(!!init.signal?.aborted)
        }
        return response
      })
      const { out, events } = await tracked('slow')
      expect(aborted).toEqual([false, false])
      expect(out.ok).toBe(true)
      expect(events.slice(0, -1).some((event) => event.confirmed || event.offline)).toBe(false)
      expect(events.at(-1)).toMatchObject({ confirmed: true, finished: true })
    } finally {
      deadline.mockRestore()
      vi.useRealTimers()
    }
  })

  it('never confirms an upload the scheduler refuses after every byte was sent', async () => {
    server.storageFault = () => new Response(null, { status: 200 })
    const { out, events } = await tracked('0123456789')
    expect(out.ok).toBe(false)
    expect(events.at(-1)).toMatchObject({ bytes: 10, total: 10, finished: true })
    expect(events.some((event) => event.confirmed)).toBe(false)
  })

  it('gives up after repeated storage failures, withdraws the upload and hides the link', async () => {
    server.storageFault = () => new Response('boom', { status: 500 })
    const out = await upload('x')
    expect(out).toMatchObject({ ok: false, errorCode: 'STORAGE_UNREACHABLE' })
    expect(JSON.stringify(out)).not.toContain('://')
    expect(storageCalls()).toHaveLength(3)
    expect(restCalls('DELETE', '/v1/attachments/')).toHaveLength(1)
    expect(
      restCalls('POST', '/v1/attachments/').filter((c) => c.url.endsWith('/complete'))
    ).toHaveLength(0)
  })

  it('names unreachable storage for dropped connections, whole files and parts alike', async () => {
    server.storageFault = () => 'drop'
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'STORAGE_UNREACHABLE' })
    server.partSize = 4
    expect(await upload('0123456789')).toMatchObject({
      ok: false,
      errorCode: 'STORAGE_UNREACHABLE'
    })
  })

  it('keeps a plain upload failure when storage answers but refuses the file', async () => {
    server.storageFault = () => new Response('bad', { status: 400 })
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'UPLOAD_FAILED' })
    server.storageFault = null
    server.createFault = json({ error_code: 'STORAGE_UNREACHABLE', error_msg: 'x' }, 503)
    expect(await upload('x')).toMatchObject({
      ok: false,
      errorCode: 'STORAGE_UNREACHABLE',
      errorMsg: 'Attachment storage is unreachable. Try again later.'
    })
  })

  it('reports an expired single upload URL without retrying it', async () => {
    server.storageFault = () => new Response('expired', { status: 403 })
    const out = await upload('x')
    expect(out).toMatchObject({ ok: false, errorCode: 'UPLOAD_LINK_EXPIRED' })
    expect(storageCalls()).toHaveLength(1)
  })

  it('maps scheduler refusals and network loss to clean errors', async () => {
    server.createFault = json(
      {
        detail: { error_code: 'TOO_LARGE', error_msg: `max 1 MB see ${STORE}/x?X-Amz-Signature=s` }
      },
      413
    )
    expect(await upload('x')).toMatchObject({ ok: false, errorCode: 'TOO_LARGE' })
    server.createFault = json(
      { detail: { error_code: 'WEIRD', error_msg: `see ${STORE}/y?sig=1` } },
      500
    )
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
    const forged = await upload('y', { draftId: `t_${'f'.repeat(16)}` })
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
  it('round-trips an append and allows an identical retry of the submitted draft', async () => {
    const parent = ('t_' + String(1).padStart(16, '0'))
    server.tasks.set(parent, {
      id: parent,
      kind: 'run',
      status: 'running',
      project: 'p-chat',
      prompt: '原消息'
    })
    const file = await upload('image', { name: '示例.png', mime: 'image/png' })
    const input = {
      expectedOwner: owner(),
      project: 'p-chat',
      prompt: '对照附图',
      continueFrom: parent,
      appendIfActive: true,
      idempotencyKey: 'same',
      attachments: [file.id!]
    }
    for (let i = 0; i < 2; i++) {
      expect(await submitTask(input)).toMatchObject({
        ok: true,
        created: false,
        appended: true,
        task: { id: parent, prompt: '原消息' },
        addition: {
          id: 'follow-up',
          prompt: '对照附图',
          state: 'pending',
          attachments: [{ id: file.id }]
        }
      })
    }
    const calls = restCalls('POST', '/v1/tasks')
    expect(calls[0].body).toMatchObject({
      continue_from: parent,
      append_if_active: true,
      idempotency_key: 'same',
      attachments: [file.id]
    })
    expect(calls[1].body).toEqual(calls[0].body)
    expect(creates()).toHaveLength(1)
  })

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
      attachments: [`a_${'0'.repeat(16)}`]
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
    const removed = await removeChatAttachment({
      expectedOwner: owner(),
      project: 'p-chat',
      id: a.id as string
    })
    expect(removed).toEqual({ ok: true })
    expect(restCalls('DELETE', `/v1/attachments/${a.id}`)).toHaveLength(1)
    const res = await submitTask({ prompt: 'p', project: 'p-chat', attachments: [a.id as string] })
    expect(res).toMatchObject({ ok: false, errorCode: 'UNKNOWN_ATTACHMENT' })

    const b = await upload('b')
    expect(
      (await submitTask({ prompt: 'p', project: 'p-chat', attachments: [b.id as string] })).ok
    ).toBe(true)
    const late = await removeChatAttachment({
      expectedOwner: owner(),
      project: 'p-chat',
      id: b.id as string
    })
    expect(late).toMatchObject({ ok: false, errorCode: 'ALREADY_SUBMITTED' })
    const more = await upload('c', { draftId: b.draftId })
    expect(more).toMatchObject({ ok: false, errorCode: 'ALREADY_SUBMITTED' })
  })

  it('refuses another project or account and unknown ids without calling the scheduler', async () => {
    const a = await upload('a')
    const other = await removeChatAttachment({
      expectedOwner: owner(),
      project: 'p-other',
      id: a.id as string
    })
    expect(other).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    mock.email = 'bob@example.invalid'
    const bob = await removeChatAttachment({
      expectedOwner: owner(),
      project: 'p-chat',
      id: a.id as string
    })
    expect(bob).toMatchObject({ ok: false, errorCode: 'DRAFT_SCOPE_MISMATCH' })
    const forged = await removeChatAttachment({
      expectedOwner: owner(),
      project: 'p-chat',
      id: '../a'
    })
    expect(forged).toMatchObject({ ok: false, errorCode: 'UNKNOWN_ATTACHMENT' })
    expect(restCalls('DELETE', '/v1/attachments/')).toHaveLength(0)
  })

  it('treats a file the scheduler already reaped as removed', async () => {
    const a = await upload('a')
    server.attachments.get(a.id as string)!.status = 'deleted'
    expect(
      await removeChatAttachment({ expectedOwner: owner(), project: 'p-chat', id: a.id as string })
    ).toEqual({
      ok: true
    })
  })
})

describe('helpers', () => {
  it('scrubs links and signatures from messages', () => {
    expect(scrubMessage(`failed ${STORE}/a?X-Amz-Signature=abc now`, 'x')).toBe(
      'failed [link hidden] now'
    )
    expect(scrubMessage('token=abc&ok', 'x')).toBe('[hidden]&ok')
    expect(scrubMessage('', 'fallback')).toBe('fallback')
  })

  it('makes safe default file names', () => {
    expect(safeFileName('..\\..\\a<b>.txt')).toBe('a_b_.txt')
    expect(safeFileName('...')).toBe('file')
    expect(safeFileName('.env')).toBe('env')
  })
})

it('copies only authorized original inputs into a fresh registered draft and checks bytes', async () => {
  const taskId = ('t_' + String(2).padStart(16, '0'))
  const task = {
    id: taskId,
    project: 'p-chat',
    kind: 'run',
    status: 'failed',
    submitter: 'alice',
    continued_from: 'prior',
    signedInputs: true,
    recovery_scope: { own: true, input_count: 1, prep_failed: true },
    error_code: 'CLOUD_RESTORE_FAILED'
  }
  server.tasks.set(taskId, task)
  const source = addOutput(taskId, 'chart.png', bytesOf('png'), { role: 'input' })
  const input = { taskId, id: source.id, expectedOwner: owner(), project: 'p-chat' }
  for (const patch of [
    { recovery_scope: undefined, result: { recovery_scope: task.recovery_scope } },
    { recovery_scope: { ...task.recovery_scope, own: false } },
    { recovery_scope: { ...task.recovery_scope, own: 'true' } },
    { recovery_scope: { ...task.recovery_scope, prep_failed: false } },
    { recovery_scope: { ...task.recovery_scope, input_count: 0 } },
    { recovery_scope: { ...task.recovery_scope, input_count: null } },
    { recovery_scope: { own: true, prep_failed: true } },
    { status: 'succeeded' },
    { project: 'p-other' },
    { signedInputs: false },
    { additions: [{ attachments: [source.id] }] }
  ]) {
    server.tasks.set(taskId, { ...task, ...patch })
    const forged = { ...input, recovery_scope: task.recovery_scope, submitter: task.submitter }
    expect((await copyChatInput(forged)).ok).toBe(false)
  }
  server.tasks.set(taskId, { ...task, submitter: 'previous display name' })
  expect((await copyChatInput({ ...input, expectedOwner: owner('other@invalid') })).ok).toBe(false)
  expect(server.storageHits).toBe(0)
  source.bytes = bytesOf('bad')
  expect((await copyChatInput(input)).ok).toBe(false)
  expect(server.attachments.size).toBe(1)
  source.bytes = bytesOf('png')
  const next = await copyChatInput(input)
  expect(next.ok).toBe(true)
  expect(next.id === source.id || next.draftId === taskId).toBe(false)
  expect(server.attachments.get(next.id!)?.bytes).toEqual(bytesOf('png'))
  expect(storageCalls().some((call) => call.headers.authorization)).toBe(false)
  const result = await submitTask({
    project: 'p-chat',
    expectedOwner: owner(),
    prompt: 'new',
    attachments: [next.id!]
  })
  expect(result.ok).toBe(true)
  expect(restCalls('POST', '/v1/tasks')[0].body).toEqual({
    project: 'p-chat',
    prompt: 'new',
    client: 'desktop',
    client_app: 'ROAN IDE',
    source: 'api',
    attachments: [next.id]
  })
})
