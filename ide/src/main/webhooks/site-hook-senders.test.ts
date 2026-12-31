import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import type { Automation } from '../../shared/automations/automation-definition'
import { webhookRuleId } from '../../shared/connector-webhook-contract'
import { SiteHookRoutes } from './site-hook-routes'
import { collectSiteEvents, localId } from './site-hook-inbox'

const baseUrl = 'https://hooks.example.test'
const root = '/v1/connector/webhooks'
const hookId = localId('hook', 'first')
const github = { operationId: 'switch', adapter: 'github', generate: true } as const
const first = {
  hookId: 'first',
  state: 'paused',
  project: 'example',
  botId: 'bot',
  automationId: 'rule',
  pendingCalls: 0,
  epoch: 3,
  adapter: 'generic',
  url: baseUrl + '/v1/hooks/old'
}
const next = {
  ...first,
  epoch: 1,
  adapter: 'github',
  hookId: 'second',
  url: baseUrl + '/v1/hooks/new'
}
const cipher = {
  encryptString: (text: string) => Buffer.from(text),
  decryptString: (bytes: Buffer) => bytes.toString()
}
let dir: string
let site: SiteHookRoutes
const open = () =>
  new SiteHookRoutes(
    dir,
    { baseUrl, key: 'fake', current: () => true },
    cipher,
    async () => 'example'
  )
const send = vi.fn<(url: string, options: RequestInit) => Promise<Response>>()
const reply = (value: unknown, status = 200) =>
  send.mockResolvedValueOnce(Response.json(value, { status }))
const capabilities = { version: 1, adapters: ['generic', 'github', 'linear', 'unknown'] }
beforeEach(async () => {
  dir = mkdtempSync(join(tmpdir(), 'hook-sender-'))
  vi.stubGlobal('fetch', send)
  send.mockReset()
  site = open()
  reply(capabilities)
  await site.discover()
  reply({ ...first, secret: 'original' })
  expect(
    (await site.routes.mint({ operationId: 'initial', botId: 'bot', automationId: 'rule' }))?.ok
  ).toBe(true)
  send.mockClear()
})
afterEach(() => {
  vi.unstubAllGlobals()
  rmSync(dir, { force: true, recursive: true })
})

it('limits senders to supported types and refuses changes to live hooks or unprocessed deliveries', async () => {
  expect(site.adapters()).toEqual(['standard', 'github', 'linear'])
  reply({ version: 1, adapters: ['generic'] })
  expect(await site.routes.setSecret(hookId, github)).toMatchObject({ ok: false, status: 400 })
  for (const current of [
    { ...first, state: 'live' },
    { ...first, pendingCalls: 1 }
  ]) {
    reply(capabilities)
    reply(current)
    expect(await site.routes.setSecret(hookId, github)).toMatchObject({ ok: false, status: 409 })
  }
  expect(send.mock.calls.every(([, init]) => init.method === 'GET')).toBe(true)
  expect(site.binding(hookId)?.remote).toBe('first')
})

it('changes to GitHub without changing the automation, including retry and restart', async () => {
  reply(capabilities)
  reply(first)
  reply({ ...next, state: 'live', secret: 'new-key' })
  reply(next)
  send.mockResolvedValueOnce(new Response(null, { status: 204 }))
  expect(await site.routes.setSecret(hookId, github)).toEqual({
    ok: true,
    value: { secret: 'new-key' }
  })
  expect(send.mock.calls.map(([url, init]) => [url.slice(baseUrl.length), init.method])).toEqual([
    ['/v1/connector', 'GET'],
    [root + '/first', 'GET'],
    [root, 'POST'],
    [root + '/second/state', 'PUT'],
    [root + '/first', 'DELETE']
  ])
  expect(
    send.mock.calls.every(
      ([url, init]) => new URL(url).origin === baseUrl && init.redirect === 'error'
    )
  ).toBe(true)
  expect(JSON.parse(String(send.mock.calls[2]?.[1].body))).toMatchObject({
    adapter: 'github',
    project: 'example',
    botId: 'bot',
    automationId: 'rule'
  })
  const restart = open()
  reply(capabilities)
  expect((await restart.routes.setSecret(hookId, github))?.ok).toBe(true)
  expect(send).toHaveBeenCalledTimes(6)
  reply({ hooks: [next, first] })
  const list = await restart.routes.list('bot')
  expect(list).toMatchObject({
    ok: true,
    value: { hooks: [{ hookId, adapter: 'github', epoch: 4, keyGeneration: 4 }] }
  })
  expect(JSON.stringify(list)).not.toContain('new-key')
  reply(next)
  expect(await restart.reveal(hookId)).toEqual({ url: next.url, key: 'new-key' })
  const incoming = {
    ...next,
    callId: 'fresh',
    event: 'push',
    receivedAt: '2026-12-10T15:00:00Z',
    payload: { ref: 'refs/heads/trunk' }
  }
  const ack = vi.fn(async () => {})
  const save = vi.fn(() => true)
  await collectSiteEvents({
    deliveries: [
      { ...incoming, callId: 'old', hookId: 'first' },
      { ...incoming, callId: 'mismatch', adapter: 'linear' },
      incoming
    ],
    automations: () => [
      {
        id: 'rule',
        enabled: true,
        bot: { botId: 'bot' },
        on: [{ id: webhookRuleId(hookId), source: 'webhook', event: 'call', rev: 1 }]
      } as unknown as Automation
    ],
    binding: (id) => restart.binding(id),
    current: () => true,
    save,
    acknowledge: ack
  })
  expect(ack).toHaveBeenCalledWith(['fresh'])
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({ epoch: 4 }),
    expect.objectContaining({ headers: expect.objectContaining({ 'x-github-event': 'push' }) }),
    true
  )
})

it('keeps the old binding if the replacement could not be paused', async () => {
  reply(capabilities)
  reply(first)
  reply({ ...next, state: 'live', secret: 'new-key' })
  reply({}, 503)
  send.mockResolvedValueOnce(new Response(null, { status: 204 }))
  expect((await site.routes.setSecret(hookId, github))?.ok).toBe(false)
  expect(site.binding(hookId)?.remote).toBe('first')
  expect(send.mock.calls.at(-1)).toMatchObject([baseUrl + root + '/second', { method: 'DELETE' }])
  expect(
    send.mock.calls.some(([url, init]) => url.endsWith('/first') && init.method === 'DELETE')
  ).toBe(false)
})

it('uses a pasted Linear key only at the site and keeps the new URL available locally', async () => {
  const linear = { ...next, adapter: 'linear' }
  const change = {
    adapter: 'linear',
    operationId: 'linear',
    secret: 'example-signing-key'
  } as const
  reply(capabilities)
  expect((await site.routes.setSecret(hookId, { ...change, secret: 'short' }))?.ok).toBe(false)
  reply(capabilities)
  reply(first)
  reply({ ...linear, state: 'live' })
  reply(linear)
  send.mockResolvedValueOnce(new Response(null, { status: 204 }))
  const result = await site.routes.setSecret(hookId, change)
  expect(result?.ok).toBe(true)
  expect(JSON.stringify(result)).not.toContain(change.secret)
  expect(open().binding(hookId)?.secret).toBeUndefined()
  reply(linear)
  expect(await open().reveal(hookId)).toEqual({ url: linear.url, key: '' })
  reply(capabilities)
  reply(linear)
  reply({ ...linear, url: baseUrl + '/v1/hooks/rotated', epoch: 2 })
  expect((await site.routes.setSecret(hookId, { ...change, operationId: 'again' }))?.ok).toBe(true)
  expect(send.mock.calls.at(-1)?.[0]).toBe(baseUrl + root + '/second/rotate')
  expect(site.binding(hookId)?.epoch).toBe(5)
})
