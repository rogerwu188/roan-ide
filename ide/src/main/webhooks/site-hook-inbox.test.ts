import { afterEach, expect, it, vi } from 'vitest'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { webhookRuleId } from '../../shared/connector-webhook-contract'
import type { Automation } from '../../shared/automations/automation-definition'
import { SiteHookRoutes } from './site-hook-routes'
import { collectSiteEvents, localId } from './site-hook-inbox'
import { WebhookHostLedger } from './webhook-host-ledger'

const remote = 'hook_42'
const hookId = localId('hook', remote)
const triggerId = webhookRuleId(hookId)
const delivery = {
  hookId: remote,
  callId: 'event1',
  botId: 'b',
  automationId: 'a',
  project: 'sample',
  adapter: 'generic',
  event: 'update',
  receivedAt: '2026-01-01T00:00:00Z',
  payload: { kind: 'ticket' }
}
const rule = {
  id: triggerId,
  source: 'webhook',
  event: 'call',
  rev: 1,
  where: [{ path: 'body.kind', op: '=', values: ['ticket'] }]
}
const automations = () => [
  { id: 'a', enabled: true, bot: { botId: 'b' }, on: [rule] } as unknown as Automation
]
const binding = () => ({ remote, project: 'sample', epoch: 1 })
afterEach(() => vi.unstubAllGlobals())

it('confirms only saved events matched to the local project, bot and rule', async () => {
  const acknowledge = vi.fn(async () => {})
  const save = vi.fn(() => true)
  const input = { automations, binding, acknowledge, save, current: () => true }
  const ignored = { ...delivery, callId: 'filtered', payload: { kind: 'other' } }
  await collectSiteEvents({
    ...input,
    deliveries: [
      delivery,
      ignored,
      { ...delivery, botId: 'different' },
      { ...delivery, project: 'other' }
    ]
  })
  expect(save).toHaveBeenCalledTimes(2)
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({ triggerId }),
    expect.objectContaining({ body: { kind: 'json', value: delivery.payload } }),
    true
  )
  expect(save).toHaveBeenCalledWith(expect.anything(), expect.anything(), false)
  expect(acknowledge).toHaveBeenCalledWith(['event1', 'filtered'])
  save.mockReturnValue(false)
  await collectSiteEvents({ ...input, deliveries: [delivery] })
  await collectSiteEvents({ ...input, current: () => false, deliveries: [delivery] })
  expect(acknowledge).toHaveBeenCalledTimes(1)
})

it('recovers a delivery after restart without duplicating it, and keeps the signing secret out of public URLs', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'site-events-'))
  try {
    const account = { baseUrl: 'https://example.test', key: 'test', current: () => true }
    const crypto = {
      encryptString: (s: string) => Buffer.from(s),
      decryptString: (b: Buffer) => b.toString()
    }
    const create = () => new SiteHookRoutes(dir, account, crypto, async () => 'sample')
    const response = {
      ...delivery,
      url: account.baseUrl + '/v1/hooks/address',
      epoch: 1,
      pendingCalls: 0,
      secret: 'example-key',
      state: 'live'
    }
    const fetcher = vi.fn(async () => Response.json(response))
    vi.stubGlobal('fetch', fetcher)
    const site = create()
    const made = await site.routes.mint({ operationId: 'operation', botId: 'b', automationId: 'a' })
    expect(made?.ok).toBe(true)
    expect(fetcher).toHaveBeenCalledWith(
      account.baseUrl + '/v1/connector/webhooks',
      expect.objectContaining({ redirect: 'error', method: 'POST' })
    )
    expect(JSON.stringify(made)).not.toContain('example-key')
    expect(JSON.stringify(made)).not.toContain('address')
    const acknowledge = vi.fn(async () => {})
    let writes = 0
    for (let i = 0; i < 2; i++) {
      const restarted = create()
      const ledger = new WebhookHostLedger(
        dir,
        () => 'account',
        () => new Set()
      )
      await collectSiteEvents({
        deliveries: [delivery],
        automations,
        binding: (id) => restarted.binding(id),
        current: () => true,
        save: (event, envelope, matched) => {
          restarted.persist(event.callId, hookId, envelope, matched)
          if (ledger.call(event.callId)) return true
          writes++
          return ledger.receive({ ...event, hookId }, Date.now())
        },
        acknowledge
      })
    }
    expect(acknowledge).toHaveBeenCalledTimes(2)
    expect(writes).toBe(1)
    expect(await create().reveal(hookId)).toEqual({ url: response.url, key: response.secret })
    expect((await create().routes.envelope(localId('call', delivery.callId)))?.ok).toBe(true)
    fetcher.mockResolvedValue(
      Response.json({ ...response, url: 'https://other.test/v1/hooks/address' })
    )
    await expect(create().reveal(hookId)).rejects.toThrow()
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
