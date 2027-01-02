import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { listModels, submitTask, supportsDispatchTools } from './roan-client'

vi.mock('electron', () => ({ app: { getPath: (name: string) => `/synthetic/${name}` } }))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () => ({ source: 'env', key: 'synthetic-key' }),
  redactKey: (text: string) => text
}))
vi.mock('./roan-settings', () => ({
  readRoanBaseUrl: async () => 'https://scheduler.example.invalid',
  readRoanSettings: () => ({ baseUrl: 'https://scheduler.example.invalid' }),
  resolveRoanBaseUrl: () => 'https://scheduler.example.invalid'
}))

const sent: { url: string; body?: Record<string, unknown> }[] = []
let reply: { status: number; body: unknown } = {
  status: 200,
  body: { id: 't_1', status: 'queued' }
}

beforeEach(() => {
  sent.length = 0
  reply = { status: 200, body: { id: 't_1', status: 'queued' } }
  vi.stubGlobal('fetch', async (url: string, init: { body?: string }) => {
    sent.push({ url, body: init.body ? JSON.parse(init.body) : undefined })
    return new Response(JSON.stringify(reply.body), { status: reply.status })
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

it('requires a known scheduler release with dispatch tools', async () => {
  for (const version of [undefined, null, 'unknown', '0.5.99', '0.5.100-rc.1']) {
    reply = { status: 200, body: { version } }
    expect(await supportsDispatchTools()).toBe(false)
  }
  for (const version of ['0.5.100', '0.6.0', '1.0.0']) {
    reply = { status: 200, body: { version } }
    expect(await supportsDispatchTools()).toBe(true)
  }
  reply = { status: 404, body: {} }
  expect(await supportsDispatchTools()).toBe(false)
  expect(sent[0].url).toBe('https://scheduler.example.invalid/v1/version')
})

it('only sets a boolean dispatch flag when starting a project conversation', async () => {
  const first = { project: 'p', prompt: 'start' }
  await submitTask(first)
  await submitTask({ ...first, allowDispatchTools: false })
  await submitTask({ ...first, allowDispatchTools: true })
  await submitTask({
    ...first,
    allowDispatchTools: true,
    continueFrom: 'parent',
    appendIfActive: true
  })
  expect(sent[0].body).not.toHaveProperty('allow_dispatch_tools')
  expect(sent[1].body?.allow_dispatch_tools).toBe(false)
  expect(sent[2].body?.allow_dispatch_tools).toBe(true)
  expect(sent[3].body).not.toHaveProperty('allow_dispatch_tools')
})

it('preserves the scheduler’s original dispatch denial even with an English alternative', async () => {
  for (const [status, code] of [
    [403, 'DISPATCH_FORBIDDEN'],
    [409, 'DISPATCH_SESSION']
  ] as const) {
    const detail = { error_code: code, error_msg: '服务端提示', error_msg_en: 'Alternative' }
    reply = { status, body: { detail } }
    expect(await submitTask({ project: 'p', prompt: 'text' })).toMatchObject({
      ok: false,
      errorCode: code,
      errorMsg: '服务端提示'
    })
  }
})

it('POST /v1/tasks carries model / reasoning_effort only when given', async () => {
  await submitTask({ prompt: 'x', project: 'p' })
  await submitTask({ prompt: 'x', project: 'p', model: 'claude-fable-5-2' })
  await submitTask({ prompt: 'x', project: 'p', model: 'gpt-6.3-astra', reasoningEffort: 'ultra' })
  const bodies = sent.map((s) => s.body ?? {})
  expect('model' in bodies[0] || 'reasoning_effort' in bodies[0]).toBe(false)
  expect(bodies[1].model).toBe('claude-fable-5-2')
  expect('reasoning_effort' in bodies[1]).toBe(false)
  expect([bodies[2].model, bodies[2].reasoning_effort]).toEqual(['gpt-6.3-astra', 'ultra'])
})

it('opts in only for chat continuations and recognizes a new child on old and new schedulers', async () => {
  await submitTask({ prompt: '新对话', appendIfActive: true })
  await submitTask({ prompt: '新建任务', continueFrom: 'parent' })
  expect(sent[0].body).not.toHaveProperty('append_if_active')
  expect(sent[1].body).not.toHaveProperty('append_if_active')
  for (const fields of [{}, { appended: false }]) {
    reply = {
      status: 201,
      body: { ...fields, id: 'child', status: 'queued', continued_from: 'parent' }
    }
    const result = await submitTask({
      prompt: '继续',
      project: 'p',
      continueFrom: 'parent',
      appendIfActive: true,
      idempotencyKey: 'turn'
    })
    expect(sent.at(-1)?.body).toMatchObject({
      prompt: '继续',
      project: 'p',
      continue_from: 'parent',
      append_if_active: true,
      idempotency_key: 'turn'
    })
    expect(result).toMatchObject({
      ok: true,
      created: true,
      appended: false,
      task: { id: 'child' }
    })
  }
})

it('keeps model notes and translates recognized error codes before display', async () => {
  reply = { status: 200, body: { id: 't_2', status: 'queued', model_note: '该模型不在可选清单内' } }
  const ok = await submitTask({ prompt: 'x', project: 'p', model: 'claude-new-9' })
  expect(ok.task?.model_note).toBe('该模型不在可选清单内')

  reply = {
    status: 400,
    body: {
      detail: { error_code: 'MODEL_ADAPTER_UNKNOWN', error_msg: '无法从模型名 foo 推出执行器类型' }
    }
  }
  const bad = await submitTask({ prompt: 'x', project: 'p', model: 'foo' })
  expect([bad.ok, bad.errorCode, bad.errorMsg]).toEqual([
    false,
    'MODEL_ADAPTER_UNKNOWN',
    'Can’t determine which executor supports this model'
  ])
})

it('an old scheduler without /v1/models fails quietly and dispatch still works', async () => {
  reply = { status: 404, body: { detail: 'Not Found' } }
  const models = await listModels()
  expect(sent[0].url).toBe('https://scheduler.example.invalid/v1/models')
  expect(models.ok).toBe(false)

  reply = { status: 200, body: { id: 't_3', status: 'queued' } }
  expect((await submitTask({ prompt: 'x', project: 'p' })).ok).toBe(true)
})

it('replays a keyed task verbatim after a transient error but never retries an append', async () => {
  const input = { project: 'p', prompt: 'text', idempotencyKey: 'safe-retry' }
  const request = vi
    .fn()
    .mockResolvedValueOnce(new Response(null, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ id: 't_1', status: 'queued' }))
    .mockResolvedValue(new Response(null, { status: 503 }))
  vi.stubGlobal('fetch', request)
  expect(await submitTask(input)).toMatchObject({ ok: true })
  expect(request).toHaveBeenCalledTimes(2)
  expect(request.mock.calls[0][1].body).toBe(request.mock.calls[1][1].body)
  expect(
    await submitTask({ ...input, continueFrom: 'parent', appendIfActive: true })
  ).toMatchObject({
    ok: false
  })
  expect(request).toHaveBeenCalledTimes(3)
  expect(await submitTask({ project: 'p', prompt: 'text' })).toMatchObject({ ok: false })
  expect(request).toHaveBeenCalledTimes(4)
})
