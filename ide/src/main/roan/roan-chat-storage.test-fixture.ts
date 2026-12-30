import { createHash } from 'node:crypto'
const STORE = 'https://storage.example.invalid'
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
    id: `a_${hex(++server.seq + 0xf000)}`,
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
    throw new TypeError(`fetch failed: socket hang up ${call.url}`)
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

export { type Call, type Att, server, hex, json, headersOf, sha, addOutput, view, storage, STORE }
