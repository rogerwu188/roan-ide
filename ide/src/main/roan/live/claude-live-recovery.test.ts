import { mkdtemp, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { expect, it, vi } from 'vitest'
import { liveAccess } from './live-client'
import { claudeLiveRecovery } from './claude-live-recovery'
import { ClaudeLiveReplay } from './claude-live-replay'

const site = vi.hoisted(() => ({
  url: 'https://site.example.invalid',
  root: '',
  creates: [] as { continue_from?: string; idempotency_key: string; model: string }[]
}))
vi.mock('electron', () => ({ app: { getPath: () => site.root } }))
vi.mock('../roan-execution-session', () => ({
  executionSignal: () => new AbortController().signal,
  activeExecution: () => undefined
}))
vi.mock('../roan-auth-status', () => ({
  getRoanAuthStatus: async () => ({
    configured: true,
    reviewOwner: 'owner',
    baseUrl: site.url,
    me: { live_v1: true, email: 'member@example.invalid' }
  })
}))
vi.mock('../roan-service-site', () => ({
  siteCredential: async () => ({ key: 'example', owner: 'owner', assertCurrent: () => {} })
}))
vi.mock('./read-history', () => ({ readResumeInstructions: () => 'history' }))
vi.mock('../roan-http', () => ({
  roanBaseUrl: () => site.url,
  roanRequest: async (
    _method: string,
    path: string,
    options: { body: (typeof site.creates)[number] }
  ) => {
    if (path === '/v1/me/live') {
      return {
        ok: true,
        data: {
          available: true,
          adapters: [{ adapter: 'claude_code', models: ['first', 'second'] }]
        }
      }
    }
    if (path === '/v1/live') {
      site.creates.push(options.body)
      return { ok: true, data: { id: `lease-${site.creates.length}` } }
    }
    throw new Error('Unexpected request')
  }
}))

const init = { type: 'control_request', request_id: 'init', request: { subtype: 'initialize' } }
const user = {
  type: 'user',
  uuid: 'original',
  message: { role: 'user', content: '  原文\n继续  ' }
}
function submitted() {
  const replay = new ClaudeLiveReplay()
  replay.input(init, JSON.stringify(init))
  replay.input(user, JSON.stringify(user))
  return replay
}

it('opens a new lease for one empty exit and manual retries only resume confirmed history', async () => {
  site.root = await mkdtemp(join(tmpdir(), 'claude-recovery-'))
  try {
    const access = await liveAccess()
    const start = { adapter: 'claude_code' as const, sessionId: 'conversation', model: 'first' }
    const session = await access.start(start)
    const desktop = claudeLiveRecovery(access, start, session, access.signal)
    const replay = submitted()
    replay.output({ type: 'user', uuid: 'original' })
    replay.output({ type: 'stream_event', event: { type: 'message_start' } })
    expect(replay.retry()).toBeDefined()
    const reply = Promise.withResolvers<string>()
    desktop.capture('private:reopen:second', 'private:', reply.resolve)
    expect(JSON.parse((await reply.promise).slice('private:reopen:'.length))).toEqual({
      id: 'lease-2',
      channel: '/v1/live/lease-2/channel'
    })
    expect(replay.resume()).toEqual({
      initialize: JSON.stringify(init),
      turns: [JSON.stringify(user)]
    })
    expect(replay.retry()).toBeUndefined()
    expect(site.creates[1].model).toBe('second')
    const manual = { ...start, resume: start.sessionId }
    const third = await access.start(manual)
    await third.confirmClaude!()
    await access.start(manual)
    await access.start(manual)
    expect(site.creates.map((row) => row.continue_from)).toEqual([
      undefined,
      undefined,
      undefined,
      'lease-3',
      'lease-3'
    ])
    expect(new Set(site.creates.map((row) => row.idempotency_key)).size).toBe(5)
  } finally {
    await rm(site.root, { recursive: true, force: true })
  }
})

it('does not duplicate answers, tool effects, rejections or an interrupted turn', () => {
  for (const output of [
    { type: 'assistant', message: { content: [{ type: 'text', text: 'answer' }] } },
    { type: 'stream_event', event: { type: 'content_block_delta', delta: { text: 'partial' } } },
    { type: 'control_request', request: { message: { method: 'tools/call' } } },
    { type: 'result', is_error: true }
  ]) {
    const replay = submitted()
    replay.output(output)
    expect(replay.retry()).toBeUndefined()
  }
  const stopped = submitted()
  stopped.cancel()
  expect(stopped.retry()).toBeUndefined()
  const racing = submitted()
  racing.retry()
  racing.cancel()
  expect(racing.resume()).toBeUndefined()
})
